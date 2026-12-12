from datetime import date, datetime, time, timedelta
from django import forms
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import FollowUp, Project
from .workspace_api import endpoint,integer,InvalidRequest
from . import work_api,follow_up_api


def end_time(start,value,previous_start=None,previous_end=None):
    end=forms.DateTimeField(required=False).clean(value)
    if end and (end<=start or end>start+timedelta(days=31)):raise InvalidRequest('End must be after start and within 31 days.')
    return end


def followups(scope):
    rows=follow_up_api.queryset(scope).filter(inquiry__branch__in=scope.branches).prefetch_related('inquiry__assigned_employees')
    if not scope.manage_employees:
        rows=rows.filter(Q(created_by=scope.user)|Q(assigned_employee__user=scope.user)|Q(inquiry__registered_by=scope.user)|
            Q(assigned_employee__isnull=True,inquiry__assigned_employee__user=scope.user)|Q(assigned_employee__isnull=True,inquiry__assigned_employees__user=scope.user)).distinct()
    return rows


@endpoint(['GET'])
def events(request):
    try:
        start=date.fromisoformat(request.GET.get('from',''))
        end=date.fromisoformat(request.GET.get('to',''))
    except ValueError:raise InvalidRequest('Choose a valid calendar date range.')
    if not 0<(end-start).days<=93:raise InvalidRequest('Choose a calendar range of 1 to 93 days. The end date is exclusive.')
    lower=timezone.make_aware(datetime.combine(start,time.min));upper=timezone.make_aware(datetime.combine(end,time.min))
    scope=request.scope
    work=work_api.rows(scope)
    follow=followups(scope)
    projects=Project.objects.filter(organization=scope.organization,branch__in=scope.branches)
    if not scope.manage_employees:projects=projects.filter(Q(assigned_employee__user=scope.user)|Q(work_items__assigned_employees__user=scope.user)|Q(work_items__assigned_employee__user=scope.user)).distinct()
    branch=request.GET.get('branch')
    if branch and branch!='all':
        get_object_or_404(scope.branches,pk=integer(branch,'branch'))
        work=work.filter(branch_id=int(branch));follow=follow.filter(inquiry__branch_id=int(branch));projects=projects.filter(branch_id=int(branch))
    employee=request.GET.get('employee')
    department=request.GET.get('department','').strip()
    if department:
        staff=scope.employees.filter(department=department)
        if not scope.manage_employees:staff=staff.filter(user=scope.user)
        work=work.filter(Q(assigned_employees__in=staff)|Q(assigned_employees__isnull=True,assigned_employee__in=staff)).distinct()
        follow=follow.filter(assigned_employee__in=staff)
        projects=projects.filter(Q(assigned_employee__in=staff)|Q(work_items__in=work)).distinct()
    if employee and employee!='all':
        staff=scope.employees if scope.manage_employees else scope.employees.filter(user=scope.user)
        employee=get_object_or_404(staff,pk=integer(employee,'employee'))
        work=work.filter(Q(assigned_employees=employee)|Q(assigned_employees__isnull=True,assigned_employee=employee)).distinct()
        follow=follow.filter(assigned_employee=employee);projects=projects.filter(assigned_employee=employee)
    if request.GET.get('include_closed')!='true':
        work=work.exclude(status__in=['Approved','Cancelled']);follow=follow.filter(status='Pending');projects=projects.exclude(status__in=['Completed','Cancelled'])
    work=work.filter(due_at__lt=upper).filter(Q(calendar_end__gt=lower)|Q(calendar_end__isnull=True,due_at__gt=lower-timedelta(hours=1)))
    follow=follow.filter(due_at__lt=upper).filter(Q(calendar_end__gt=lower)|Q(calendar_end__isnull=True,due_at__gt=lower-timedelta(minutes=30)))
    projects=projects.filter(expected_completion__gte=start,expected_completion__lt=end).select_related('customer','branch','assigned_employee__user')
    kind=request.GET.get('kind','all')
    if kind not in ('all','work','followup','project'):raise InvalidRequest('Choose a valid calendar type.')
    search=request.GET.get('search','').strip()[:200]
    if search:
        work=work.filter(Q(title__icontains=search)|Q(customer__name__icontains=search)|Q(project__name__icontains=search))
        follow=follow.filter(Q(inquiry__customer__name__icontains=search)|Q(notes__icontains=search)|Q(action__icontains=search))
        projects=projects.filter(Q(name__icontains=search)|Q(customer__name__icontains=search))
    total=0;result=[];now=timezone.now()
    if kind in ('all','work'):
        total+=work.count()
        for row in work.order_by('due_at','pk')[:1001]:
            team=list(row.assigned_employees.all()) or [row.assigned_employee]
            editable=scope.manage_employees and row.status not in ('Approved','Cancelled')
            result.append({'id':f'work:{row.pk}','source_id':row.pk,'kind':'work','type':row.work_type,'title':row.title,'start':row.due_at.isoformat(),
                'end':(row.calendar_end or row.due_at+timedelta(hours=1)).isoformat(),'all_day':False,'customer':row.customer.name if row.customer_id else 'Internal task','project':row.project.name if row.project else '',
                'branch':row.branch.name,'branch_id':row.branch_id,'employees':[{'id':e.pk,'name':str(e)} for e in team],
                'status':row.status,'priority':row.priority,'location':row.location,'notes':row.instructions,'version':row.version,
                'end_inferred':row.calendar_end is None,'can_edit':editable,'can_cancel':editable,'overdue':row.due_at<now and row.status not in ('Submitted','Approved','Cancelled'),'url':f'/work/{row.pk}'})
    if kind in ('all','followup'):
        total+=follow.count()
        for row in follow.order_by('due_at','pk')[:1001]:
            detail=follow_up_api.serialize(row,scope)
            result.append({'id':f'followup:{row.pk}','source_id':row.pk,'kind':'followup','type':row.action,'title':row.action+' · '+row.inquiry.customer.name,
                'start':row.due_at.isoformat(),'end':(row.calendar_end or row.due_at+timedelta(minutes=30)).isoformat(),'all_day':False,'customer':row.inquiry.customer.name,
                'project':'','branch':row.inquiry.branch.name,'branch_id':row.inquiry.branch_id,'employees':[{'id':row.assigned_employee_id,'name':str(row.assigned_employee)}] if row.assigned_employee else [],
                'status':row.status,'priority':row.priority,'location':'','notes':row.notes,'version':row.version,'can_edit':detail['can_reschedule'],'can_cancel':detail['can_cancel'],
                'end_inferred':row.calendar_end is None,'overdue':detail['overdue'],'url':f'/customers/{row.inquiry.customer_id}/followups'})
    if kind in ('all','project'):
        total+=projects.count()
        for row in projects.order_by('expected_completion','pk')[:1001]:
            result.append({'id':f'project:{row.pk}','source_id':row.pk,'kind':'project','type':'Project deadline','title':row.name,'start':row.expected_completion.isoformat(),
                'end':(row.expected_completion+timedelta(days=1)).isoformat(),'all_day':True,'customer':row.customer.name,'project':row.name,'branch':row.branch.name,'branch_id':row.branch_id,
                'employees':[{'id':row.assigned_employee_id,'name':str(row.assigned_employee)}] if row.assigned_employee else [],'status':row.status,'priority':'Medium','location':row.site_address,
                'notes':row.notes,'version':None,'can_edit':False,'can_cancel':False,'overdue':row.expected_completion<timezone.localdate() and row.status not in ('Completed','Cancelled'),'url':f'/projects/{row.pk}'})
    result.sort(key=lambda row:(row['start'],row['id']))
    return JsonResponse({'results':result[:1000],'count':total,'truncated':total>1000,'timezone':str(timezone.get_current_timezone()),'from':str(start),'to':str(end)})
