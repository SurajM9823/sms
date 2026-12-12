"""Employee participation metrics with unique totals and reproducible evidence."""
import json
from datetime import date, timedelta
from decimal import Decimal
from django.db.models import Q, Value
from django.db.models.functions import Concat
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import CustomerActivity, Inquiry, Sale, Project, WorkItem, FollowUp, DailyReport, FieldReport
from .workspace_api import endpoint, integer, InvalidRequest, paginate
from .workspace_exports import export_response
from . import report_api

METRICS = {
    'inquiries': 'Assigned inquiries', 'won': 'Won inquiries', 'lost': 'Lost inquiries',
    'open': 'Open inquiries', 'on_hold': 'On-hold inquiries', 'conversion_rate': 'Finalized conversion %',
    'followups': 'Follow-ups due', 'followups_completed': 'Completed follow-ups',
    'followups_pending': 'Pending follow-ups', 'followups_overdue': 'Overdue follow-ups',
    'followups_cancelled': 'Cancelled follow-ups', 'followup_completion_rate': 'Follow-up completion %',
    'site_visits': 'Visits / meetings recorded', 'visits_approved': 'Approved visits / meetings',
    'tasks': 'Tasks due', 'tasks_approved': 'Approved tasks', 'tasks_submitted': 'Awaiting review',
    'tasks_returned': 'Returned tasks', 'tasks_open': 'Open / returned tasks', 'tasks_overdue': 'Overdue tasks',
    'tasks_cancelled': 'Cancelled tasks', 'task_completion_rate': 'Task approval %',
    'projects': 'Assigned projects', 'projects_active': 'Active projects', 'projects_completed': 'Completed projects',
    'sales_count': 'Sales involved', 'sales_value': 'Sales involved NPR',
    'daily_reports': 'Daily reports', 'field_reports': 'Field reports',
}
GROUPS = {
    'overview': ['inquiries', 'won', 'lost', 'conversion_rate', 'followups_overdue', 'site_visits', 'tasks_approved', 'tasks_overdue', 'sales_count', 'sales_value'],
    'inquiries': ['inquiries', 'won', 'lost', 'open', 'on_hold', 'conversion_rate'],
    'followups': ['followups', 'followups_completed', 'followups_pending', 'followups_overdue', 'followups_cancelled', 'followup_completion_rate'],
    'work': ['site_visits', 'visits_approved', 'tasks', 'tasks_approved', 'tasks_submitted', 'tasks_returned', 'tasks_open', 'tasks_overdue', 'tasks_cancelled', 'task_completion_rate'],
    'sales-projects': ['sales_count', 'sales_value', 'projects', 'projects_active', 'projects_completed'],
    'reports': ['daily_reports', 'field_reports'],
    'all': list(METRICS),
}
DEFINITIONS = {
    'attribution': 'Current employee assignments are used, not historical ownership or a commission split. Each participant receives one involvement count; overall totals count each matching record once. Unassigned records and non-employee activity authors are excluded. Never add employee sales values to calculate revenue.',
    'inquiries': 'Inquiries registered in the selected period, credited to their current assigned team. The legacy lead is used only when the team is empty. Won, Lost and On Hold are current stages; Open excludes all three.',
    'conversion_rate': 'Won / (Won + Lost) × 100 for the inquiry registration cohort. Open and On Hold are excluded. No finalized inquiries = N/A.',
    'followups': 'Follow-up due date determines the period. Counts use the current assigned employee and current status. Overdue means Pending and due before the report timestamp.',
    'followup_completion_rate': 'Completed / (all follow-ups minus Cancelled) × 100. No eligible follow-ups = N/A.',
    'site_visits': 'Actual activity date determines the period. Site visits, measurements and meetings linked to work credit the current work team; independent activities credit the recording employee. An activity is counted once, regardless of how many times work was submitted. Approved visits require currently Approved linked work.',
    'tasks': 'Task due date determines the period. Statuses are current, not a historical snapshot. Open includes Assigned, In Progress and Returned; Awaiting review means Submitted. Overdue excludes Submitted, Approved and Cancelled.',
    'task_completion_rate': 'Approved / (all tasks minus Cancelled) × 100. Submitted work is awaiting review, not approved. No eligible tasks = N/A.',
    'projects': 'Projects created in the period, credited to the current assigned employee. Active and Completed refer to current project status.',
    'sales_value': 'Sale date determines the period. Each selected employee is shown the full value of sales they participated in, labelled involvement. The overall total counts each sale once. No financial allocation is inferred.',
    'reports': 'Daily/field report date determines the period. Manual reports are separate from actual visit records and are not added to visit counts.',
    'scope': 'Owners see organization employees; branch managers see employees in their authorized branch; other users see only themselves. Branch filters select current employee branches and matching record branches. Inactive employees can be included for historical reporting. This is not historical branch/ownership attribution after staff transfers.',
}
RATES = {'conversion_rate', 'followup_completion_rate', 'task_completion_rate'}
DETAIL_SECTION = {**{key: 'inquiries' for key in ['inquiries', 'won', 'lost', 'open', 'on_hold', 'conversion_rate']},
    **{key: 'followups' for key in ['followups', 'followups_completed', 'followups_pending', 'followups_overdue', 'followups_cancelled', 'followup_completion_rate']},
    **{key: 'work' for key in ['tasks', 'tasks_approved', 'tasks_submitted', 'tasks_returned', 'tasks_open', 'tasks_overdue', 'tasks_cancelled', 'task_completion_rate']},
    'site_visits': 'site-visits', 'visits_approved': 'site-visits',
    'projects': 'projects', 'projects_active': 'projects', 'projects_completed': 'projects',
    'sales_count': 'sales', 'sales_value': 'sales', 'daily_reports': 'daily', 'field_reports': 'field'}


def period(request):
    today = timezone.localdate()
    try:
        start = date.fromisoformat(request.GET.get('from') or today.replace(day=1).isoformat())
        end = date.fromisoformat(request.GET.get('to') or today.isoformat())
    except ValueError: raise InvalidRequest('Use valid dates in YYYY-MM-DD format.')
    if start > end: raise InvalidRequest('From date must be on or before To date.')
    return start, end


def employee_scope(request):
    scope = request.scope
    employees = scope.employees.select_related('user__branch', 'designation').order_by('user__first_name', 'user__last_name', 'user__username', 'pk')
    if not scope.manage_employees: employees = employees.filter(user=scope.user)
    branch = request.GET.get('branch')
    if branch and branch != 'all':
        get_object_or_404(scope.branches, pk=integer(branch, 'branch'))
        employees = employees.filter(user__branch_id=int(branch))
    selected = request.GET.get('employee')
    if selected and selected != 'all':
        get_object_or_404(employees, pk=integer(selected, 'employee'))
        employees = employees.filter(pk=int(selected))
    status = request.GET.get('employment', 'all')
    if status not in ('all', 'Active', 'Inactive'): raise InvalidRequest('Choose Active, Inactive or all employment statuses.')
    if status != 'all': employees = employees.filter(user__is_active=status == 'Active')
    search = request.GET.get('search', '').strip()[:200]
    if search:
        employees = employees.annotate(display_name=Concat('user__first_name',Value(' '),'user__last_name')).filter(Q(display_name__icontains=search) | Q(user__first_name__icontains=search) | Q(user__last_name__icontains=search) |
            Q(user__username__icontains=search) | Q(employee_code__icontains=search) |
            Q(department__icontains=search) | Q(designation__name__icontains=search))
    department = request.GET.get('department', '').strip()
    if department: employees = employees.filter(department=department)
    return list(employees)


def team_filter(field, lead, ids):
    # The multi-select is authoritative; never add a stale legacy lead to it.
    return Q(**{f'{field}__pk__in': ids}) | Q(**{f'{field}__isnull': True, f'{lead}__in': ids})


def sources(request, start, end, employees):
    scope = request.scope
    ids = [employee.pk for employee in employees]
    branches = scope.branches
    selected = request.GET.get('branch')
    if selected and selected != 'all': branches = branches.filter(pk=int(selected))
    branch = {'branch__in': branches}
    org = {'organization': scope.organization}
    def between(rows, field): return rows.filter(**{field+'__gte': start, field+'__lte': end}).distinct()
    inquiries = Inquiry.objects.filter(customer__organization=scope.organization, **branch).filter(team_filter('assigned_employees', 'assigned_employee_id', ids))
    sales = Sale.objects.filter(**org, **branch, is_voided=False).filter(team_filter('employees', 'employee_id', ids))
    work = WorkItem.objects.filter(**org, **branch).filter(team_filter('assigned_employees', 'assigned_employee_id', ids))
    visits = CustomerActivity.objects.filter(customer__organization=scope.organization, activity_type__in=['Site visit', 'Measurement', 'Meeting'], **branch).filter(
        Q(work_item__isnull=True, recorded_by__employee__pk__in=ids) |
        team_filter('work_item__assigned_employees', 'work_item__assigned_employee_id', ids))
    return {
        'inquiries': between(inquiries, 'created_at__date'),
        'sales': between(sales, 'date'),
        'work': between(work, 'due_at__date'),
        'site-visits': between(visits, 'occurred_at__date'),
        'followups': between(FollowUp.objects.filter(inquiry__customer__organization=scope.organization,
            inquiry__branch__in=branches, assigned_employee_id__in=ids), 'due_at__date'),
        'projects': between(Project.objects.filter(**org, **branch, assigned_employee_id__in=ids), 'created_at__date'),
        'daily': between(DailyReport.objects.filter(**branch, employee_id__in=ids), 'date'),
        'field': between(FieldReport.objects.filter(**branch, employee_id__in=ids), 'date'),
    }


def empty_totals():
    return {key: Decimal('0.00') if key == 'sales_value' else 0 for key in METRICS if key not in RATES}


def finish(row):
    def rate(numerator, denominator):
        return str((Decimal(numerator)*100/denominator).quantize(Decimal('0.01'))) if denominator else None
    row['conversion_rate'] = rate(row['won'], row['won']+row['lost'])
    row['followup_completion_rate'] = rate(row['followups_completed'], row['followups']-row['followups_cancelled'])
    row['task_completion_rate'] = rate(row['tasks_approved'], row['tasks']-row['tasks_cancelled'])
    row['sales_value'] = str(row['sales_value'].quantize(Decimal('0.01')))
    return row


def aggregate(datasets, employees, now):
    rows = {employee.pk: {'id':employee.pk, 'employee':str(employee), 'employee_code':employee.employee_code,
        'branch':employee.user.branch.name, 'department':employee.department, 'designation':employee.designation.name,
        'employment':'Active' if employee.user.is_active else 'Inactive', **empty_totals()} for employee in employees}
    total = empty_totals()
    user_ids = {employee.user_id: employee.pk for employee in employees}
    def add(participants, values):
        participants = set(participants) & rows.keys()
        if not participants: return
        for key, value in values.items():
            total[key] += value
            for pk in participants: rows[pk][key] += value
    def team(item, field, fallback):
        selected = [employee.pk for employee in getattr(item, field).all()]
        return selected or ([fallback] if fallback else [])
    for item in datasets['inquiries'].prefetch_related('assigned_employees').iterator(chunk_size=500):
        values = {'inquiries':1, 'won':int(item.status=='Won'), 'lost':int(item.status=='Lost'),
            'on_hold':int(item.status=='On Hold'), 'open':int(item.status not in ('Won','Lost','On Hold'))}
        add(team(item, 'assigned_employees', item.assigned_employee_id), values)
    for item in datasets['followups'].iterator(chunk_size=500):
        add([item.assigned_employee_id], {'followups':1, 'followups_completed':int(item.status=='Completed'),
            'followups_pending':int(item.status=='Pending'), 'followups_cancelled':int(item.status=='Cancelled'),
            'followups_overdue':int(item.status=='Pending' and item.due_at<now)})
    for item in datasets['work'].prefetch_related('assigned_employees').iterator(chunk_size=500):
        add(team(item, 'assigned_employees', item.assigned_employee_id), {'tasks':1, 'tasks_approved':int(item.status=='Approved'),
            'tasks_submitted':int(item.status=='Submitted'), 'tasks_returned':int(item.status=='Returned'),
            'tasks_open':int(item.status in ('Assigned','In Progress','Returned')), 'tasks_cancelled':int(item.status=='Cancelled'),
            'tasks_overdue':int(item.status not in ('Submitted','Approved','Cancelled') and item.due_at<now)})
    for item in datasets['site-visits'].select_related('work_item').prefetch_related('work_item__assigned_employees').iterator(chunk_size=500):
        work = getattr(item, 'work_item', None)
        participants = team(work, 'assigned_employees', work.assigned_employee_id) if work else [user_ids.get(item.recorded_by_id)]
        add(participants, {'site_visits':1, 'visits_approved':int(bool(work and work.status=='Approved'))})
    for item in datasets['sales'].prefetch_related('employees').iterator(chunk_size=500):
        add(team(item, 'employees', item.employee_id), {'sales_count':1, 'sales_value':item.amount})
    for item in datasets['projects'].iterator(chunk_size=500):
        add([item.assigned_employee_id], {'projects':1, 'projects_active':int(item.status=='Active'), 'projects_completed':int(item.status=='Completed')})
    for section, metric in [('daily','daily_reports'), ('field','field_reports')]:
        for item in datasets[section].iterator(chunk_size=500): add([item.employee_id], {metric:1})
    return [finish(row) for row in rows.values()], finish(total)


def evidence(rows, metric, now):
    if metric in ('won','lost','on_hold'): return rows.filter(status={'won':'Won','lost':'Lost','on_hold':'On Hold'}[metric])
    if metric == 'open': return rows.exclude(status__in=['Won','Lost','On Hold'])
    if metric == 'conversion_rate': return rows.filter(status__in=['Won','Lost'])
    if metric.startswith('followups_'):
        if metric == 'followups_overdue': return rows.filter(status='Pending', due_at__lt=now)
        return rows.filter(status={'followups_completed':'Completed','followups_pending':'Pending','followups_cancelled':'Cancelled'}[metric])
    if metric == 'followup_completion_rate': return rows.exclude(status='Cancelled')
    if metric.startswith('tasks_'):
        if metric == 'tasks_open': return rows.filter(status__in=['Assigned','In Progress','Returned'])
        if metric == 'tasks_overdue': return rows.filter(due_at__lt=now).exclude(status__in=['Submitted','Approved','Cancelled'])
        return rows.filter(status={'tasks_approved':'Approved','tasks_submitted':'Submitted','tasks_returned':'Returned','tasks_cancelled':'Cancelled'}[metric])
    if metric == 'task_completion_rate': return rows.exclude(status='Cancelled')
    if metric == 'visits_approved': return rows.filter(work_item__status='Approved')
    if metric in ('projects_active','projects_completed'): return rows.filter(status='Active' if metric=='projects_active' else 'Completed')
    return rows


@endpoint(['GET'])
def performance(request):
    start, end = period(request)
    now = timezone.now()
    employees = employee_scope(request)
    group = request.GET.get('group', 'overview')
    if group not in GROUPS: raise InvalidRequest('Choose a supported performance metric group.')
    mode = request.GET.get('view', 'employees')
    if mode not in ('employees','records'): raise InvalidRequest('Choose employee totals or supporting records.')
    if request.GET.get('format') and request.GET['format'] not in ('csv','xlsx','print'): raise InvalidRequest('Choose CSV, Excel or print format.')
    if mode == 'records':
        selected = integer(request.GET.get('detail_employee'), 'detail employee')
        employee = next((employee for employee in employees if employee.pk==selected), None)
        if not employee:
            from django.http import Http404
            raise Http404
        metric = request.GET.get('metric', 'inquiries')
        if metric not in DETAIL_SECTION: raise InvalidRequest('Choose a supported performance metric.')
        section = DETAIL_SECTION[metric]
        rows = evidence(sources(request,start,end,[employee])[section],metric,now)
        if section == 'work':
            rows = rows.select_related('customer','branch','project','assigned_employee__user').prefetch_related('assigned_employees__user','categories')
        rows, serialize, columns = report_api.dataset(request,section,rows)
        if request.GET.get('format'):
            headers = [col['label'] for col in columns]+['Performance employee','Performance metric','Period from','Period to','Report timestamp','Date basis']
            return export_response(request, 'Employee performance records', headers,
                ([record.get(col['key'],'') for col in columns]+[str(employee),METRICS[metric],str(start),str(end),now.isoformat(),report_api.DATE_LABELS[section]] for record in (serialize(row) for row in rows)))
        response = paginate(request,rows,serialize)
        content = json.loads(response.content)
        content.update(columns=columns, employee=str(employee), metric=metric, metric_label=METRICS[metric],
            date_basis=report_api.DATE_LABELS[section], period={'from':str(start),'to':str(end)}, as_of=now.isoformat())
        return JsonResponse(content)
    rows, totals = aggregate(sources(request,start,end,employees),employees,now)
    sort = request.GET.get('sort','employee')
    descending = sort.startswith('-')
    field = sort.lstrip('-')
    if field not in {'employee', *METRICS}: raise InvalidRequest('Choose a supported sort column.')
    def value(row):
        if field == 'employee': return row['employee'].casefold()
        if field in RATES: return Decimal(row[field]) if row[field] is not None else Decimal('-1')
        return Decimal(row[field])
    rows.sort(key=lambda row: (value(row), row['employee'].casefold(), row['id']), reverse=descending)
    previous = None
    if request.GET.get('compare') == 'true':
        length = end-start+timedelta(days=1)
        try: previous_start, previous_end = start-length, start-timedelta(days=1)
        except OverflowError: raise InvalidRequest('The comparison period falls outside the supported calendar.')
        old_rows, old_totals = aggregate(sources(request,previous_start,previous_end,employees),employees,now)
        previous = {'from':str(previous_start),'to':str(previous_end),'totals':old_totals}
        by_id = {row['id']:row for row in old_rows}
        for row in rows: row['previous'] = {key:by_id[row['id']][key] for key in METRICS}
    columns = [{'key':key,'label':label} for key,label in [('employee','Employee'),('employee_code','Code'),('branch','Current branch'),('department','Department'),('designation','Designation'),('employment','Employment')] + [(key,METRICS[key]) for key in GROUPS[group]]]
    if request.GET.get('format'):
        export_columns = list(columns)
        if previous:
            export_columns += [{'key':'previous_'+key,'label':'Previous period '+METRICS[key]} for key in GROUPS[group]]
            export_columns += [{'key':'previous_from','label':'Previous period from'},{'key':'previous_to','label':'Previous period to'}]
        export_columns += [{'key':'period_from','label':'Period from'}, {'key':'period_to','label':'Period to'}, {'key':'as_of','label':'Report timestamp'}, {'key':'attribution','label':'Attribution'},{'key':'date_basis','label':'Date definitions'}]
        def export_row(row):
            output = {**row,'period_from':str(start),'period_to':str(end),'as_of':now.isoformat(),'attribution':DEFINITIONS['attribution'],
                'date_basis':'Inquiry/project creation; follow-up/task due; actual visit; sale date; daily/field report date. Current assignment and status.',
                'previous_from':previous['from'] if previous else '', 'previous_to':previous['to'] if previous else ''}
            output.update({'previous_'+key:value for key,value in row.get('previous',{}).items()})
            return [output.get(col['key']) if output.get(col['key']) is not None else 'N/A' for col in export_columns]
        return export_response(request,'Employee performance report',[col['label'] for col in export_columns],(export_row(row) for row in rows))
    response = paginate(request,rows,lambda row:row)
    content = json.loads(response.content)
    content.update(columns=columns,totals=totals,previous_period=previous,definitions=DEFINITIONS,
        period={'from':str(start),'to':str(end)},as_of=now.isoformat(),groups=list(GROUPS),metric_labels=METRICS,
        date_basis='Each metric uses its documented date basis; stages, statuses and assignment are current.')
    return JsonResponse(content)
