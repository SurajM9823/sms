"""Scoped dashboard read models. Financial totals are saved sales, never payments."""
from datetime import date,timedelta
from decimal import Decimal
from django.db.models import Q,Count,Sum,Min,Max,Exists,OuterRef,Case,When,Value,CharField,IntegerField
from django.db.models.functions import TruncMonth
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import Employee,Customer,Inquiry,Sale,Project,WorkItem,FollowUp,FollowUpChange,WorkEvent,CustomerActivity,DailyReport,FieldReport,InquiryStageChange,ProjectStageChange,SmsMessage,SmsCampaign,OfficeDocument,CustomFormSubmission,LeaveRequest
from .workspace_api import endpoint,integer,InvalidRequest,paginate
from . import report_api,performance_api,calendar_api,work_api


def context(request):
    start,end=performance_api.period(request)
    if (end-start).days>3660:raise InvalidRequest('Choose a dashboard period of ten years or less.')
    scope=request.scope;datasets=report_api.bases(scope)
    datasets['sales']=datasets['sales'].filter(is_voided=False)
    branch=request.GET.get('branch','all')
    if branch!='all':
        get_object_or_404(scope.branches,pk=integer(branch,'branch'))
        for key in datasets:
            datasets[key]=datasets[key].filter(**{('inquiry__branch_id' if key=='followups' else 'branch_id'):int(branch)})
    employees=scope.employees
    if not scope.manage_employees:employees=employees.filter(user=scope.user)
    if branch!='all':employees=employees.filter(user__branch_id=int(branch))
    selected=request.GET.get('employee')
    if selected and selected!='all':
        employee=get_object_or_404(employees,pk=integer(selected,'employee'));employees=employees.filter(pk=employee.pk)
    department=request.GET.get('department','').strip()
    if department:employees=employees.filter(department=department)
    if not scope.manage_employees or selected not in (None,'','all') or department:
        ids=employees.values('pk');users=employees.values('user_id')
        datasets['inquiries']=datasets['inquiries'].filter(performance_api.team_filter('assigned_employees','assigned_employee_id',ids)).distinct()
        datasets['sales']=datasets['sales'].filter(performance_api.team_filter('employees','employee_id',ids)).distinct()
        datasets['work']=datasets['work'].filter(performance_api.team_filter('assigned_employees','assigned_employee_id',ids)).distinct()
        datasets['projects']=datasets['projects'].filter(Q(assigned_employee_id__in=ids)|Q(work_items__in=datasets['work'])).distinct()
        for key in ('visits','site-visits'):
            datasets[key]=datasets[key].filter(Q(recorded_by_id__in=users)|Q(work_item__in=datasets['work'])).distinct()
        datasets['followups']=datasets['followups'].filter(assigned_employee_id__in=ids)
        for key in ('daily','field'):datasets[key]=datasets[key].filter(employee_id__in=ids)
        datasets['customers']=datasets['customers'].filter(Q(inquiries__in=datasets['inquiries'])|Q(sales__in=datasets['sales'])|Q(projects__in=datasets['projects'])).distinct()
    return start,end,datasets,employees


def cohort(rows,field,start,end):return rows.filter(**{field+'__range':(start,end)})
def money(rows):return format(Sale.objects.filter(pk__in=rows.values('pk')).aggregate(value=Sum('amount'))['value'] or Decimal('0.00'),'.2f')
def count_groups(rows,field):return [{'label':row[field] or 'Unspecified','filter_value':row[field],'count':row['count']} for row in rows.order_by().values(field).annotate(count=Count('pk',distinct=True)).order_by('-count',field)]
def percentage(n,d):return format(Decimal(n)*100/Decimal(d),'.1f') if d else None


@endpoint(['GET'])
def dashboard(request):
    start,end,data,employees=context(request);scope=request.scope;now=timezone.now();today=timezone.localdate()
    section=request.GET.get('section','overview')
    def period(key,a=start,b=end):return cohort(data[key],report_api.DATE_FIELDS[key],a,b)
    def report_url(section,**extra):
        from urllib.parse import urlencode
        query={'from':str(start),'to':str(end),'branch':request.GET.get('branch','all'),**extra}
        return f'/reports/{section}?'+urlencode(query)
    if section=='overview':
        length=end-start+timedelta(days=1)
        try:old_start,old_end=start-length,start-timedelta(days=1)
        except OverflowError:raise InvalidRequest('The comparison period is outside the supported calendar.')
        def values(a,b):
            inquiries=period('inquiries',a,b);projects=period('projects',a,b)
            return {'customers':data['customers'].filter(created_at__date__lte=b).count(),'new_customers':period('customers',a,b).count(),
                'inquiries':inquiries.count(),'open_inquiries':inquiries.exclude(status__in=['Won','Lost']).count(),'converted':inquiries.filter(status='Won').count(),
                'sales':money(period('sales',a,b)),'active_projects':projects.filter(status='Active').count(),'completed_projects':projects.filter(status='Completed').count(),
                'pending_tasks':period('work',a,b).filter(status__in=['Assigned','In Progress','Returned']).count()}
        current,old=values(start,end),values(old_start,old_end)
        labels={'customers':'Customers to period end','new_customers':'New customers','inquiries':'Inquiries registered','open_inquiries':'Open inquiries','converted':'Converted inquiries','sales':'Recorded sales · NPR','active_projects':'Active projects · cohort','completed_projects':'Completed projects · cohort','pending_tasks':'Pending tasks · due cohort'}
        sections={'customers':'customers','new_customers':'customers','inquiries':'inquiries','open_inquiries':'inquiries','converted':'inquiries','sales':'sales','active_projects':'projects','completed_projects':'projects','pending_tasks':'work'}
        cards=[{'key':key,'label':labels[key],'value':current[key],'previous':old[key],'change':percentage(Decimal(current[key])-Decimal(old[key]),Decimal(old[key])) if Decimal(old[key]) else None,'url':report_url(sections[key])} for key in labels]
        cards.append({'key':'active_employees','label':'Active employees · current','value':employees.filter(user__is_active=True).count(),'previous':None,'change':None,'url':'/employees'})
        return JsonResponse({'cards':cards,'period':{'from':str(start),'to':str(end)},'previous_period':{'from':str(old_start),'to':str(old_end)},'as_of':now.isoformat(),'scope':'Organization' if scope.owner else 'Branch' if scope.manage_employees else 'My work',
            'departments':list((scope.employees if scope.manage_employees else scope.employees.filter(user=scope.user)).exclude(department='').order_by('department').values_list('department',flat=True).distinct())})
    if section=='sales':
        rows=Sale.objects.filter(pk__in=period('sales').values('pk'));monthly=(end-start).days>93
        grouped=rows.order_by().annotate(bucket=TruncMonth('date')).values('bucket').annotate(value=Sum('amount'),count=Count('pk')).order_by('bucket') if monthly else rows.order_by().values('date').annotate(value=Sum('amount'),count=Count('pk')).order_by('date')
        trend=[{'label':str(row['bucket'] if monthly else row['date'])[:7 if monthly else 10],'value':str(row['value']),'count':row['count']} for row in grouped]
        values={row['label']:row for row in trend};trend=[];cursor=start.replace(day=1) if monthly else start
        while cursor<=end:
            label=cursor.isoformat()[:7 if monthly else 10]
            trend.append(values.get(label,{'label':label,'value':'0.00','count':0}))
            cursor=(cursor.replace(day=28)+timedelta(days=4)).replace(day=1) if monthly else cursor+timedelta(days=1)
        branches=[{'label':row['branch__name'],'value':str(row['value']),'count':row['count'],'url':report_url('sales',branch=row['branch_id'])} for row in rows.order_by().values('branch_id','branch__name').annotate(value=Sum('amount'),count=Count('pk')).order_by('-value')]
        categories=count_groups(rows,'categories__name')
        from .models import SaleItem
        category_revenue=[{'label':row['product__category__name'] or 'Uncategorized','value':format(row['value'],'.2f'),'category_id':row['product__category_id']} for row in SaleItem.objects.filter(sale__in=rows,product__isnull=False).order_by().values('product__category_id','product__category__name').annotate(value=Sum('line_total')).order_by('-value')]
        return JsonResponse({'total':money(rows),'count':rows.count(),'trend':trend,'bucket':'Month' if monthly else 'Day','branches':branches,'categories':categories,'category_revenue':category_revenue,'category_basis':'Sale involvement count; a sale may include several categories. Priced inventory bills additionally allocate net revenue to their saved item categories; historical summaries have no allocated revenue.','currency':'NPR'})
    if section=='crm':
        rows=period('inquiries');won=rows.filter(status='Won').count();lost=rows.filter(status='Lost').count()
        follow=period('followups');eligible=follow.exclude(status='Cancelled').count();completed=follow.filter(status='Completed').count()
        from .models import Inquiry as InquiryModel
        stage_counts={row['label']:row['count'] for row in count_groups(rows,'status')}
        return JsonResponse({'stages':[{'label':label,'count':stage_counts.get(value,0),'url':report_url('inquiries',status=value)} for value,label in InquiryModel.STAGES],
            'sources':count_groups(rows,'source'),'categories':count_groups(rows,'categories__name'),'conversion':{'won':won,'lost':lost,'rate':percentage(won,won+lost)},
            'followups':{'statuses':count_groups(follow,'status'),'completion_rate':percentage(completed,eligible),'outcomes':count_groups(follow.filter(status='Completed'),'outcome'),
            'rescheduled':FollowUpChange.objects.filter(follow_up__in=data['followups'],kind='Rescheduled',changed_at__date__range=(start,end)).values('follow_up_id').distinct().count()},
            'basis':'Inquiry registration cohort; follow-up due cohort; stages/statuses are current.'})
    if section=='projects':
        rows=period('projects')
        scoped_work=data['work'];active_work=scoped_work.exclude(status__in=['Approved','Cancelled'])
        issues=active_work.filter(work_type='Project issue')
        projects=rows.annotate(task_count=Count('work_items',filter=Q(work_items__in=scoped_work),distinct=True),approved=Count('work_items',filter=Q(work_items__in=scoped_work,work_items__status='Approved'),distinct=True),
            issue_count=Count('work_items',filter=Q(work_items__in=issues),distinct=True),late_count=Count('work_items',filter=Q(work_items__in=active_work,work_items__due_at__lt=now),distinct=True)).select_related('customer','assigned_employee__user','stage')
        health_rows=rows.annotate(has_issues=Exists(issues.filter(project_id=OuterRef('pk'))),has_late=Exists(active_work.filter(project_id=OuterRef('pk'),due_at__lt=now))).annotate(health=Case(
            When(status='Completed',then=Value('Completed')),When(status='Cancelled',then=Value('Cancelled')),
            When(expected_completion__lt=today,then=Value('Delayed')),
            When(Q(has_late=True)|Q(has_issues=True)|Q(expected_completion__lte=today+timedelta(days=7)),then=Value('At Risk')),
            When(expected_completion__isnull=True,then=Value('No deadline')),default=Value('On Track'),output_field=CharField()))
        rank=Case(*[When(health=label,then=Value(index)) for index,label in enumerate(['Delayed','At Risk','No deadline','On Track','Completed','Cancelled'])],output_field=IntegerField())
        ids=list(health_rows.annotate(health_rank=rank).order_by('health_rank','expected_completion','pk').values_list('pk','health')[:12])
        by_id={row.pk:row for row in projects.filter(pk__in=[pk for pk,state in ids])}
        items=[]
        for pk,state in ids:
            project=by_id[pk]
            items.append({'id':project.pk,'name':project.name,'customer':project.customer.name,'employee':str(project.assigned_employee) if project.assigned_employee else 'Unassigned','phase':project.stage.name if project.stage else 'Unspecified',
                'deadline':str(project.expected_completion or ''),'issues':project.issue_count,'health':state,'progress':percentage(project.approved,project.task_count),'url':f'/projects/{project.pk}'})
        return JsonResponse({'statuses':count_groups(rows,'status'),'phases':count_groups(rows,'stage__name'),'health':count_groups(health_rows,'health'),
            'attention':items,'health_truncated':False,'basis':'Creation cohort. Health: deadline passed, or overdue tasks/open issues/deadline within seven days. Progress is approved linked tasks / all linked tasks, not construction completion.'})
    if section=='operations':
        work=data['work'];follow=data['followups'];pending=follow.filter(status='Pending');open_work=work.exclude(status__in=['Approved','Cancelled'])
        def task_rows(rows):return [{'id':row.pk,'title':row.title,'customer':row.customer.name if row.customer_id else 'Internal task','employee':str(row.assigned_employee),'due':row.due_at.isoformat(),'priority':row.priority,'status':row.status,'url':f'/work/{row.pk}'} for row in rows.select_related('customer','assigned_employee__user').order_by('due_at','pk')[:10]]
        def follow_rows(rows):return [{'id':row.pk,'title':row.action,'customer':row.inquiry.customer.name,'employee':str(row.assigned_employee) if row.assigned_employee else 'Unassigned','due':row.due_at.isoformat(),'priority':row.priority,'status':row.status,'url':f'/customers/{row.inquiry.customer_id}/followups'} for row in rows.select_related('inquiry__customer','assigned_employee__user').order_by('due_at','pk')[:10]]
        overdue=open_work.exclude(status='Submitted').filter(due_at__lt=now);late_follow=pending.filter(due_at__lt=now)
        alerts=[]
        for item in task_rows(overdue):alerts.append({**item,'kind':'Task overdue','severity':'High' if item['priority']!='High' else 'Critical','next_action':'Review or reschedule work'})
        for item in follow_rows(late_follow):alerts.append({**item,'kind':'Follow-up overdue','severity':'High','next_action':'Contact the customer and record an outcome'})
        for item in task_rows(work.filter(status='Submitted')):alerts.append({**item,'kind':'Awaiting review','severity':'Normal','next_action':'Review submission'})
        for item in task_rows(open_work.filter(work_type='Project issue')):alerts.append({**item,'kind':'Open project issue','severity':'High' if item['priority']=='High' else 'Normal','next_action':'Review issue and reassign work if needed'})
        for row in data['projects'].exclude(status__in=['Completed','Cancelled']).filter(expected_completion__lt=today).select_related('customer','assigned_employee__user').order_by('expected_completion')[:10]:
            alerts.append({'id':row.pk,'title':row.name,'customer':row.customer.name,'employee':str(row.assigned_employee) if row.assigned_employee else 'Unassigned','due':str(row.expected_completion),'kind':'Project deadline passed','severity':'High','next_action':'Review project deadline and open issues','url':f'/projects/{row.pk}'})
        unassigned=data['inquiries'].filter(assigned_employee__isnull=True,assigned_employees__isnull=True).exclude(status__in=['Won','Lost'])
        for row in unassigned.select_related('customer').order_by('created_at')[:8]:alerts.append({'id':row.pk,'title':f'Inquiry #{row.pk}','customer':row.customer.name,'employee':'Unassigned','due':row.created_at.isoformat(),'kind':'Unassigned inquiry','severity':'Normal','next_action':'Review inquiry assignment','url':f'/customers/{row.customer_id}/inquiries'})
        ranks={'Critical':0,'High':1,'Normal':2};alerts.sort(key=lambda item:(ranks[item['severity']],item['due']))
        from .leave_requests import approved_full_day_leave_employee_ids
        from .schedule_api import non_working_branch_ids_for_day
        missing=employees.filter(user__is_active=True,daily_report_required=True).filter(Q(joined_on__isnull=True)|Q(joined_on__lte=today)).exclude(pk__in=data['daily'].filter(date=today).values('employee_id')).exclude(pk__in=approved_full_day_leave_employee_ids(scope.organization,today))
        off_branches=non_working_branch_ids_for_day(scope.organization,missing.values_list('user__branch_id',flat=True).distinct(),today)
        if off_branches:missing=missing.exclude(user__branch_id__in=off_branches)
        leave_base=LeaveRequest.objects.filter(organization=scope.organization,branch__in=scope.branches)
        if request.GET.get('branch','all')!='all':leave_base=leave_base.filter(branch_id=int(request.GET['branch']))
        dept_param=request.GET.get('department','').strip()
        if dept_param or (request.GET.get('employee') not in (None,'','all')):leave_base=leave_base.filter(employee__in=employees)
        if scope.manage_employees:
            pending_leaves=leave_base.exclude(employee__user=scope.user).filter(status__in=['pending','cancellation_requested']).count()
        else:
            pending_leaves=leave_base.filter(employee__user=scope.user,status__in=['pending','cancellation_requested']).count()
        on_leave_today=(leave_base if scope.manage_employees else leave_base.filter(employee__user=scope.user)).filter(status='approved',start_date__lte=today,end_date__gte=today).values('employee_id').distinct().count()
        return JsonResponse({'today':str(today),'counts':{'Follow-ups due today':pending.filter(due_at__date=today).count(),'Overdue follow-ups':late_follow.count(),'Tasks due today':work.filter(due_at__date=today).count(),'In progress':work.filter(status='In Progress').count(),'Overdue tasks':overdue.count(),'Awaiting review':work.filter(status='Submitted').count(),
            'Visits scheduled today':work.filter(work_type__in=['Site visit','Measurement','Meeting'],due_at__date=today).exclude(status='Cancelled').count(),'Visits recorded today':data['site-visits'].filter(occurred_at__date=today).count(),'Daily reports today':data['daily'].filter(date=today).count(),'Missing required reports':missing.count(),'Pending leave approvals':pending_leaves,'On leave today':on_leave_today,'Open project issues':open_work.filter(work_type='Project issue').count()},
            'upcoming':follow_rows(pending.filter(due_at__gte=now)),'overdue':task_rows(overdue),'alerts':alerts[:35],
            'missing':[{'id':e.pk,'name':str(e),'url':f'/employees/daily?employee={e.pk}&date={today}'} for e in missing[:10]],'basis':'Current backlog and today; all dates for overdue work. Branch/employee/department filters apply. Missing reports exclude configured weekly offs, active holidays, and approved full-day leaves.'})
    if section=='customers':
        rows=data['customers'].annotate(activity_count=Count('activities',filter=Q(activities__in=data['visits'],activities__occurred_at__date__range=(start,end)),distinct=True),
            inquiry_count=Count('inquiries',filter=Q(inquiries__in=data['inquiries']),distinct=True),project_count=Count('projects',filter=Q(projects__in=data['projects'],projects__status='Active'),distinct=True))
        def customer_record(row):return {'id':row.pk,'name':row.name,'mobile':row.mobile,'activities':row.activity_count,'inquiries':row.inquiry_count,'projects':row.project_count,'url':f'/customers/{row.pk}'}
        repeat=data['sales'].order_by().values('customer_id').annotate(count=Count('pk')).filter(count__gt=1).count()
        return JsonResponse({'recent':[customer_record(row) for row in rows.filter(created_at__date__range=(start,end)).order_by('-created_at')[:8]],'active':[customer_record(row) for row in rows.filter(activity_count__gt=0).order_by('-activity_count','pk')[:8]],'repeat_customers':repeat,'lost_opportunities':period('inquiries').filter(status='Lost').count(),'multiple_inquiries':rows.filter(inquiry_count__gt=1).count()})
    if section=='communications':
        result={'sms_available':scope.has_permission('view_sms')}
        if scope.has_permission('view_sms'):
            messages=period('sms');campaigns=SmsCampaign.objects.filter(organization=scope.organization,created_at__date__range=(start,end))
            if request.GET.get('branch','all')!='all':campaigns=campaigns.filter(branch_id=int(request.GET['branch']))
            result.update(statuses=count_groups(messages,'status'),total=messages.count(),campaigns=[{'id':row.pk,'title':row.name if hasattr(row,'name') else f'Campaign #{row.pk}','created_at':row.created_at.isoformat(),'url':'/sms/history'} for row in campaigns.order_by('-pk')[:5]],delivery_rate=None)
        return JsonResponse(result)
    if section=='records':
        metric=request.GET.get('metric','inquiries');which=metric
        if metric in ('customers','new_customers'):rows=data['customers'].filter(created_at__date__lte=end) if metric=='customers' else period('customers');which='customers'
        elif metric in ('inquiries','open_inquiries','converted','finalized_inquiries'):
            rows=period('inquiries');which='inquiries'
            if metric=='open_inquiries':rows=rows.exclude(status__in=['Won','Lost'])
            if metric=='converted':rows=rows.filter(status='Won')
            if metric=='finalized_inquiries':rows=rows.filter(status__in=['Won','Lost'])
            if request.GET.get('status'):rows=rows.filter(status=request.GET['status'])
            if request.GET.get('source'):rows=rows.filter(source=request.GET['source'])
        elif metric=='sales':
            rows=period('sales')
            if request.GET.get('category'):rows=rows.filter(categories__name=request.GET['category']).distinct()
            if request.GET.get('category_missing')=='true':rows=rows.filter(categories__isnull=True)
        elif metric in ('repeat_customers','multiple_inquiries'):
            source=data['sales'] if metric=='repeat_customers' else data['inquiries']
            ids=source.order_by().values('customer_id').annotate(total=Count('pk',distinct=True)).filter(total__gt=1).values('customer_id')
            rows=data['customers'].filter(pk__in=ids);which='customers'
        elif metric in ('customer_activities','customer_inquiries','customer_projects'):
            which={'customer_activities':'visits','customer_inquiries':'inquiries','customer_projects':'projects'}[metric]
            rows=period('visits') if metric=='customer_activities' else data[which]
            if metric=='customer_projects':rows=rows.filter(status='Active')
        elif metric=='sms':
            scope.require_permission('view_sms');rows=period('sms')
            if request.GET.get('status'):rows=rows.filter(status=request.GET['status'])
        elif metric in ('projects','active_projects','completed_projects'):
            rows=period('projects');which='projects'
            if metric!='projects':rows=rows.filter(status='Active' if metric=='active_projects' else 'Completed')
            if request.GET.get('health'):
                rows=rows.annotate(has_issues=Exists(data['work'].filter(project_id=OuterRef('pk'),work_type='Project issue').exclude(status__in=['Approved','Cancelled'])),has_late=Exists(data['work'].filter(project_id=OuterRef('pk'),due_at__lt=now).exclude(status__in=['Approved','Cancelled'])))
                rows=rows.annotate(health=Case(When(status='Completed',then=Value('Completed')),When(status='Cancelled',then=Value('Cancelled')),When(expected_completion__lt=today,then=Value('Delayed')),When(Q(has_late=True)|Q(has_issues=True)|Q(expected_completion__lte=today+timedelta(days=7)),then=Value('At Risk')),When(expected_completion__isnull=True,then=Value('No deadline')),default=Value('On Track'),output_field=CharField())).filter(health=request.GET['health'])
        elif metric in ('pending_tasks','overdue_tasks','awaiting_review','issues','tasks_today','in_progress','visits_scheduled_today','project_tasks'):
            which='work';rows=period('work') if metric=='pending_tasks' else data['work']
            if metric=='pending_tasks':rows=rows.filter(status__in=['Assigned','In Progress','Returned'])
            if metric=='overdue_tasks':rows=rows.filter(due_at__lt=now).exclude(status__in=['Submitted','Approved','Cancelled'])
            if metric=='awaiting_review':rows=rows.filter(status='Submitted')
            if metric=='issues':rows=rows.filter(work_type='Project issue').exclude(status__in=['Approved','Cancelled'])
            if metric=='tasks_today':rows=rows.filter(due_at__date=today)
            if metric=='in_progress':rows=rows.filter(status='In Progress')
            if metric=='visits_scheduled_today':rows=rows.filter(work_type__in=['Site visit','Measurement','Meeting'],due_at__date=today).exclude(status='Cancelled')
        elif metric in ('followups','followups_today','overdue_followups','eligible_followups','rescheduled_followups'):
            which='followups';rows=period('followups') if metric in ('followups','eligible_followups') else data['followups'].filter(status='Pending')
            if metric=='eligible_followups':rows=rows.exclude(status='Cancelled')
            if metric=='rescheduled_followups':rows=data['followups'].filter(changes__kind='Rescheduled',changes__changed_at__date__range=(start,end)).distinct()
            if metric=='followups_today':rows=rows.filter(due_at__date=today)
            if metric=='overdue_followups':rows=rows.filter(due_at__lt=now)
            if request.GET.get('status'):rows=rows.filter(status=request.GET['status'])
            if request.GET.get('outcome'):rows=rows.filter(status='Completed',outcome=request.GET['outcome'])
        elif metric in ('visits_today','daily_today'):
            which='site-visits' if metric=='visits_today' else 'daily'
            rows=data[which].filter(**{('occurred_at__date' if which=='site-visits' else 'date'):today})
        elif metric in ('active_employees','missing_reports'):
            from .leave_requests import approved_full_day_leave_employee_ids
            from .schedule_api import non_working_branch_ids_for_day
            rows=employees.filter(user__is_active=True).select_related('user__branch','designation').order_by('user__first_name','pk')
            if metric=='missing_reports':
                rows=rows.filter(daily_report_required=True).filter(Q(joined_on__isnull=True)|Q(joined_on__lte=today)).exclude(pk__in=data['daily'].filter(date=today).values('employee_id')).exclude(pk__in=approved_full_day_leave_employee_ids(scope.organization,today))
                off_branches=non_working_branch_ids_for_day(scope.organization,rows.values_list('user__branch_id',flat=True).distinct(),today)
                if off_branches:rows=rows.exclude(user__branch_id__in=off_branches)
            response=paginate(request,rows,lambda e:{'id':e.pk,'employee':str(e),'branch':e.user.branch.name,'department':e.department,'designation':e.designation.name,'_url':'/employees'})
            payload=__import__('json').loads(response.content);payload['columns']=[{'key':k,'label':v} for k,v in [('employee','Employee'),('branch','Branch'),('department','Department'),('designation','Designation')]]
            return JsonResponse(payload)
        else:raise InvalidRequest('Choose a supported dashboard metric.')
        if request.GET.get('customer'):
            customer=get_object_or_404(data['customers'],pk=integer(request.GET['customer'],'customer'))
            if which not in ('customers','inquiries','sales','projects','work','visits','site-visits','followups'):raise InvalidRequest('This metric cannot be filtered by customer.')
            rows=rows.filter(**{('pk' if which=='customers' else 'inquiry__customer_id' if which=='followups' else 'customer_id'):customer.pk})
        if request.GET.get('project'):
            project=get_object_or_404(data['projects'],pk=integer(request.GET['project'],'project'))
            if which!='work':raise InvalidRequest('This metric cannot be filtered by project.')
            rows=rows.filter(project=project)
        if which=='work' and request.GET.get('task_status'):rows=rows.filter(status=request.GET['task_status'])
        rows,serializer,columns=report_api.dataset(request,which,rows)
        response=paginate(request,rows,serializer);payload=__import__('json').loads(response.content);payload['columns']=columns;return JsonResponse(payload)
    if section=='timeline':
        category=request.GET.get('category','all');items=[]
        def add(rows,cat,serializer):
            if category not in ('all',cat):return
            for row in rows:items.append(serializer(row))
        def event(id,kind,title,actor,stamp,url,category):return {'id':id,'kind':kind,'title':title,'actor':actor,'date':stamp.isoformat(),'url':url,'category':category}
        add(period('customers').order_by('-created_at')[:100],'CRM',lambda r:event(f'customer:{r.pk}','Customer registered',r.name,'',r.created_at,f'/customers/{r.pk}','CRM'))
        add(period('inquiries').select_related('customer','registered_by').order_by('-created_at')[:100],'CRM',lambda r:event(f'inquiry:{r.pk}','Inquiry registered',r.customer.name,work_api.name(r.registered_by),r.created_at,f'/customers/{r.customer_id}/inquiries','CRM'))
        add(InquiryStageChange.objects.filter(inquiry__in=data['inquiries'],changed_at__date__range=(start,end)).select_related('inquiry__customer','changed_by').order_by('-changed_at')[:100],'CRM',lambda r:event(f'inquiry-stage:{r.pk}','Inquiry stage changed',f'{r.inquiry.customer.name}: {r.to_stage}',work_api.name(r.changed_by),r.changed_at,f'/customers/{r.inquiry.customer_id}/inquiries','CRM'))
        add(FollowUpChange.objects.filter(follow_up__in=data['followups'],changed_at__date__range=(start,end)).select_related('follow_up__inquiry__customer','changed_by').order_by('-changed_at')[:100],'CRM',lambda r:event(f'followup-change:{r.pk}',f'Follow-up {r.kind.lower()}',r.follow_up.inquiry.customer.name,work_api.name(r.changed_by),r.changed_at,f'/customers/{r.follow_up.inquiry.customer_id}/followups','CRM'))
        add(period('visits').select_related('customer','recorded_by').order_by('-occurred_at')[:100],'CRM',lambda r:event(f'activity:{r.pk}',r.activity_type,r.customer.name,work_api.name(r.recorded_by),r.occurred_at,f'/customers/{r.customer_id}/activities','CRM'))
        add(period('sales').select_related('customer','recorded_by').order_by('-created_at')[:100],'Sales',lambda r:event(f'sale:{r.pk}','Sale recorded',f'{r.customer.name} · NPR {r.amount}',work_api.name(r.recorded_by),r.created_at,f'/customers/{r.customer_id}/sales','Sales'))
        add(WorkEvent.objects.filter(work__in=data['work'],created_at__date__range=(start,end)).select_related('work','actor').order_by('-created_at')[:100],'Tasks',lambda r:event(f'work-event:{r.pk}',r.action,r.work.title,work_api.name(r.actor),r.created_at,f'/work/{r.work_id}','Tasks'))
        add(ProjectStageChange.objects.filter(project__in=data['projects'],changed_at__date__range=(start,end)).select_related('project','changed_by').order_by('-changed_at')[:100],'Projects',lambda r:event(f'phase:{r.pk}','Project phase changed',f'{r.project.name} · {r.to_stage}',work_api.name(r.changed_by),r.changed_at,f'/projects/{r.project_id}','Projects'))
        add(period('projects').select_related('created_by').order_by('-created_at')[:100],'Projects',lambda r:event(f'project:{r.pk}','Project created',r.name,work_api.name(r.created_by),r.created_at,f'/projects/{r.pk}','Projects'))
        from . import document_api,custom_form_api
        documents=document_api._document_queryset(scope).filter(created_at__date__range=(start,end))
        forms=custom_form_api.submissions(scope).filter(created_at__date__range=(start,end))
        branch=request.GET.get('branch','all')
        if branch!='all':documents=documents.filter(branch_id=int(branch));forms=forms.filter(branch_id=int(branch))
        if not scope.manage_employees or request.GET.get('employee') not in (None,'','all') or request.GET.get('department'):
            documents=documents.filter(uploaded_by_id__in=employees.values('user_id'));forms=forms.filter(created_by_id__in=employees.values('user_id'))
        add(documents.order_by('-created_at')[:100],'Documents',lambda r:event(f'document:{r.pk}','Document uploaded',r.original_name,work_api.name(r.uploaded_by),r.created_at,'/documents','Documents'))
        add(forms.order_by('-created_at')[:100],'Forms',lambda r:event(f'form:{r.pk}','Form submitted',r.form.name,work_api.name(r.created_by),r.created_at,f'/forms/submissions/{r.pk}','Forms'))
        if scope.has_permission('view_sms'):
            campaigns=SmsCampaign.objects.filter(organization=scope.organization,created_at__date__range=(start,end)).select_related('created_by')
            if branch!='all':campaigns=campaigns.filter(branch_id=int(branch))
            if request.GET.get('employee') not in (None,'','all') or request.GET.get('department'):campaigns=campaigns.filter(created_by_id__in=employees.values('user_id'))
            add(campaigns.order_by('-created_at')[:100],'Communications',lambda r:event(f'campaign:{r.pk}','SMS campaign created',f'Campaign #{r.pk}',work_api.name(r.created_by),r.created_at,'/sms/campaigns','Communications'))
        for key in ('daily','field'):
            add(period(key).select_related('employee__user').order_by('-submitted_at')[:100],'Employees',lambda r,key=key:event(f'{key}:{r.pk}',f'{key.title()} report',str(r.employee),str(r.employee),r.submitted_at,f'/employees/{key}?report={r.pk}&date={r.date}','Employees'))
        items.sort(key=lambda row:row['date'],reverse=True)
        response=paginate(request,items,lambda row:row)
        payload=__import__('json').loads(response.content);payload.update(bounded=True,basis='Up to 100 latest records per available source in the selected period; not a complete administrative audit log.')
        return JsonResponse(payload)
    raise InvalidRequest('Choose a supported dashboard section.')
