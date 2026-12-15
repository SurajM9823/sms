from django.db.models.signals import post_save, m2m_changed
from django.dispatch import receiver
from django.utils import timezone
from .models import WorkEvent, Inquiry, InquiryStageChange, FollowUp, FollowUpChange, Project, ProjectStageChange, ProjectActivity, Sale, Customer, DailyReport, FieldReport, Employee, LeaveEvent
from .notifications import emit, supervisors


@receiver(post_save, sender=WorkEvent, dispatch_uid='inbox_work_event')
def work_event(sender, instance, created, raw=False, **kwargs):
    if not created or raw: return
    work = instance.work
    labels = {'Assigned':'Work assigned', 'reassign':'Work reassigned', 'participants':'Work team updated',
        'reschedule':'Work rescheduled', 'submit':'Work awaiting review', 'return':'Work returned for correction',
        'approve':'Work approved', 'cancel':'Work cancelled', 'start':'Work started'}
    if instance.action not in labels: return
    team = [e.user for e in work.assigned_employees.select_related('user')] or [work.assigned_employee.user]
    reviewers = list(supervisors(work.branch))
    recipients = reviewers if instance.action in ('submit', 'start') else team + reviewers
    # A participant must never receive a request to approve their own team submission.
    if instance.action == 'submit': recipients = [u for u in recipients if u.pk not in [t.pk for t in team]]
    emit(work.organization, recipients, f'work-event:{instance.pk}', 'work_'+instance.action.lower(),
        f'{labels[instance.action]}: {work.title}',
        f'{work.customer.name if work.customer_id else "Internal task"} · {work.branch.name}\nType: {work.work_type} · Status: {work.status}\n'
        f'Due: {timezone.localtime(work.due_at).strftime("%d %b %Y %H:%M %Z")}\n{instance.notes}',
        f'/work/{work.pk}', instance.actor_id)
    if instance.action in ('reassign', 'participants'):
        previous = work.events.exclude(pk=instance.pk).order_by('-pk').first()
        if previous:
            old_ids = {row['id'] for row in previous.snapshot.get('employees', [])}
            if previous.snapshot.get('employee_id'): old_ids.add(previous.snapshot['employee_id'])
            new_ids = set(work.assigned_employees.values_list('pk', flat=True)) | {work.assigned_employee_id}
            removed = Employee.objects.filter(pk__in=old_ids-new_ids).select_related('user')
            emit(work.organization, [e.user for e in removed], f'work-removed:{instance.pk}', 'work_removed',
                f'Work assignment ended: {work.title}', f'{work.branch.name}\n{instance.notes}', '/work', instance.actor_id)


@receiver(m2m_changed, sender=Inquiry.assigned_employees.through, dispatch_uid='inbox_inquiry_assignment')
def inquiry_team(sender, instance, action, reverse, pk_set, **kwargs):
    if action != 'post_add' or reverse or not pk_set: return
    employees = instance.assigned_employees.filter(pk__in=pk_set).select_related('user')
    emit(instance.customer.organization, [e.user for e in employees], f'inquiry-assigned:{instance.pk}',
        'inquiry_assigned', f'Inquiry assigned: {instance.customer.name}',
        f'{instance.branch.name} · {instance.source}\n{instance.requirements}', f'/customers/{instance.customer_id}/inquiries', instance.registered_by_id)


@receiver(post_save, sender=FollowUp, dispatch_uid='inbox_followup')
def followup(sender, instance, created, raw=False, **kwargs):
    if not created or raw: return
    recipients = [instance.assigned_employee.user] if instance.assigned_employee_id else list(supervisors(instance.inquiry.branch))
    emit(instance.inquiry.customer.organization, recipients, f'followup:{instance.pk}:created', 'followup_assigned',
        f'Follow-up scheduled: {instance.inquiry.customer.name}', f'{instance.action}\nDue: {instance.due_at}\n{instance.notes}',
        f'/customers/{instance.inquiry.customer_id}/followups', instance.created_by_id)


@receiver(post_save, sender=FollowUpChange, dispatch_uid='inbox_followup_change')
def followup_change(sender, instance, created, raw=False, **kwargs):
    if not created or raw: return
    item = instance.follow_up
    recipients = [item.assigned_employee.user] if item.assigned_employee_id else []
    emit(item.inquiry.customer.organization, recipients + list(supervisors(item.inquiry.branch)), f'followup-change:{instance.pk}',
        'followup_changed', f'Follow-up {instance.kind.lower()}: {item.inquiry.customer.name}',
        f'{item.action}\n{instance.reason}\nDue: {instance.new_due_at}', f'/customers/{item.inquiry.customer_id}/followups', instance.changed_by_id)


@receiver(post_save, sender=ProjectStageChange, dispatch_uid='inbox_project_phase')
@receiver(post_save, sender=ProjectActivity, dispatch_uid='inbox_project_activity')
def project_event(sender, instance, created, raw=False, **kwargs):
    if not created or raw: return
    project = instance.project
    recipients = list(supervisors(project.branch))
    if project.assigned_employee_id: recipients.append(project.assigned_employee.user)
    phase = sender is ProjectStageChange
    emit(project.organization, recipients, f'project:{"phase" if phase else "activity"}:{instance.pk}',
        'project_updated', f'{"Project phase changed" if phase else instance.activity_type}: {project.name}',
        f'{project.customer.name} · {project.branch.name}\n'+
        (f'{instance.from_stage} → {instance.to_stage}\n{instance.reason}' if phase else instance.notes),
        f'/projects/{project.pk}', instance.changed_by_id if phase else instance.recorded_by_id)


@receiver(post_save, sender=Project, dispatch_uid='inbox_project_created')
def project_created(sender, instance, created, raw=False, **kwargs):
    if not created or raw: return
    recipients = list(supervisors(instance.branch))
    if instance.assigned_employee_id: recipients.append(instance.assigned_employee.user)
    emit(instance.organization, recipients, f'project-created:{instance.pk}', 'project_assigned',
        f'Project created: {instance.name}', f'{instance.customer.name} · {instance.branch.name}\nStatus: {instance.status}',
        f'/projects/{instance.pk}', instance.created_by_id)


@receiver(post_save, sender=InquiryStageChange, dispatch_uid='inbox_inquiry_stage')
def inquiry_stage(sender, instance, created, raw=False, **kwargs):
    if not created or raw: return
    inquiry = instance.inquiry
    team = [e.user for e in inquiry.assigned_employees.select_related('user')]
    emit(inquiry.customer.organization, team + list(supervisors(inquiry.branch)), f'inquiry-stage:{instance.pk}',
        'inquiry_stage', f'Inquiry updated: {inquiry.customer.name}',
        f'{instance.from_stage} → {instance.to_stage}\n{instance.reason}', f'/customers/{inquiry.customer_id}/inquiries', instance.changed_by_id)


@receiver(post_save, sender=Sale, dispatch_uid='inbox_sale')
def sale(sender, instance, created, raw=False, **kwargs):
    if not created or raw: return
    emit(instance.organization, supervisors(instance.branch), f'sale:{instance.pk}', 'sale_recorded',
        f'Sale recorded: {instance.customer.name}', f'{instance.branch.name}\nReference: {instance.reference}\nAmount: NPR {instance.amount}',
        f'/customers/{instance.customer_id}/sales', instance.recorded_by_id)


@receiver(post_save, sender=Customer, dispatch_uid='inbox_customer_created')
@receiver(post_save, sender=Inquiry, dispatch_uid='inbox_inquiry_created')
def registration(sender, instance, created, raw=False, **kwargs):
    if not created or raw: return
    inquiry = sender is Inquiry
    customer = instance.customer if inquiry else instance
    emit(customer.organization, supervisors(instance.branch), f'{"inquiry" if inquiry else "customer"}-created:{instance.pk}',
        'registration', f'{"Inquiry" if inquiry else "Customer"} registered: {customer.name}',
        f'{instance.branch.name}'+(f'\nSource: {instance.source}\n{instance.requirements}' if inquiry else ''),
        f'/customers/{customer.pk}/'+('inquiries' if inquiry else 'overview'), instance.registered_by_id if inquiry else None)


@receiver(post_save, sender=DailyReport, dispatch_uid='inbox_daily_report')
@receiver(post_save, sender=FieldReport, dispatch_uid='inbox_field_report')
def report(sender, instance, created, raw=False, **kwargs):
    if not created or raw: return
    kind = 'daily' if sender is DailyReport else 'field'
    emit(instance.branch.organization, supervisors(instance.branch), f'{kind}-report:{instance.pk}', 'employee_report',
        f'{kind.title()} report submitted: {instance.employee}', f'{instance.branch.name}\nReport date: {instance.date}',
        f'/employees/{kind}', instance.employee.user_id)


def notify_leave_event(instance):
    req = instance.leave_request
    emp_user = req.employee.user
    emp_name = emp_user.get_full_name() or emp_user.username
    date_span = f'{req.start_date.isoformat()}' if req.start_date == req.end_date else f'{req.start_date.isoformat()} to {req.end_date.isoformat()}'
    summary = f'{req.branch.name} · {req.leave_type.name} ({req.calculated_days} day(s), {date_span})'
    if instance.reason:
        summary = f'{summary}\n{instance.reason}'

    approver_actions = {
        'submitted': ('leave_submitted', f'Leave request submitted: {emp_name}'),
        'resubmitted': ('leave_resubmitted', f'Leave request resubmitted: {emp_name}'),
        'cancellation_requested': ('leave_cancellation_requested', f'Leave cancellation requested: {emp_name}'),
    }
    employee_actions = {
        'approved': ('leave_approved', f'Leave approved: {req.leave_type.name}'),
        'rejected': ('leave_rejected', f'Leave rejected: {req.leave_type.name}'),
        'returned': ('leave_returned', f'Leave returned for correction: {req.leave_type.name}'),
        'cancellation_approved': ('leave_cancellation_approved', f'Leave cancellation approved: {req.leave_type.name}'),
        'cancellation_rejected': ('leave_cancellation_rejected', f'Leave cancellation rejected: {req.leave_type.name}'),
        'payroll_finalized': ('leave_payroll_finalized', f'Leave payroll finalized: {req.leave_type.name}'),
        'payroll_correction': ('leave_payroll_correction', f'Leave payroll correction recorded: {req.leave_type.name}'),
    }

    if instance.action in approver_actions:
        kind, title = approver_actions[instance.action]
        recipients = list(supervisors(req.branch))
        if req.assigned_approver:
            recipients.append(req.assigned_approver)
        if req.delegated_approver:
            recipients.append(req.delegated_approver)
        recipients = [u for u in recipients if u.pk != emp_user.pk]
        emit(req.organization, recipients, f'leave-event:{instance.pk}', kind, title, summary, '/leave/approvals', instance.actor_id)
    elif instance.action in employee_actions:
        kind, title = employee_actions[instance.action]
        emit(req.organization, [emp_user], f'leave-event:{instance.pk}', kind, title, summary, '/leave/my', instance.actor_id)
    elif instance.action == 'delegated':
        if req.delegated_approver and req.delegated_approver_id != emp_user.pk:
            emit(req.organization, [req.delegated_approver], f'leave-delegate:{instance.pk}', 'leave_delegated',
                f'Leave approval delegated: {emp_name}', summary, '/leave/approvals', instance.actor_id)
        emit(req.organization, [emp_user], f'leave-event:{instance.pk}', 'leave_delegated',
            f'Leave approver updated: {req.leave_type.name}', summary, '/leave/my', instance.actor_id)


@receiver(post_save, sender=LeaveEvent, dispatch_uid='inbox_leave_event')
def leave_event_receiver(sender, instance, created, raw=False, **kwargs):
    if not created or raw:
        return
    notify_leave_event(instance)
