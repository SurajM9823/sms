"""Transactional SMS outbox. Only the scheduled worker calls the provider."""
from datetime import datetime, time, timedelta
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, F
from django.utils import timezone
from .models import SmsRule, SmsMessage, SmsGateway, SmsPolicy, Employee, FollowUp, WorkItem, Organization
from .customer_api import normalize_mobile
from . import sparrow
from .sms_rendering import PLACEHOLDERS, validate_template, saved_identity, render_message


RULES = {
    'customer_registered': ('Customer welcome', 'Customer', 'Hello {customer}, welcome to {organization}. Thank you for registering.'),
    'inquiry_registered': ('Inquiry confirmation', 'Customer', 'Hello {customer}, your inquiry #{inquiry} has been registered with {organization}.'),
    'sale_recorded': ('Purchase confirmation', 'Customer', 'Thank you {customer}. Purchase {reference}, NPR {amount}, is recorded at {organization}.'),
    'showroom_visit': ('Showroom visit thank-you', 'Customer', 'Thank you {customer} for visiting {organization}.'),
    'site_visit': ('Site visit update', 'Customer', 'Hello {customer}, your site visit with {organization} has been recorded.'),
    'birthday': ('Employee birthday', 'Employee', 'Happy birthday {employee}! Best wishes from {organization}.'),
    'joining_anniversary': ('Employee joining anniversary', 'Employee', 'Happy work anniversary {employee}! Thank you from {organization}.'),
    'followup_due': ('Follow-up approaching', 'Assigned employee', '{employee}, follow-up for {customer} is due {due_at}. {organization}'),
    'followup_overdue': ('Follow-up overdue', 'Assigned employee and branch managers', 'Overdue follow-up: {customer}, due {due_at}. {organization}'),
    'work_assigned': ('Work assigned / reassigned / rescheduled', 'Assigned employee', '{employee}, work assigned: {title}. Due {due_at}. {organization}'),
    'work_returned': ('Work returned for correction', 'Assigned employee', '{employee}, work needs correction: {title}. Open the work record for review notes. {organization}'),
    'work_approved': ('Work approved', 'Assigned employee', '{employee}, your work has been approved: {title}. {organization}'),
    'work_overdue': ('Work overdue', 'Assigned employee and branch managers', 'Overdue work: {title}, for {customer}, due {due_at}. {organization}'),
    'project_phase': ('Project phase changed', 'Assigned employee', 'Project {project} is now in phase {phase}. {organization}'),
}


def seed_rules(organization):
    for trigger, (_, _, template) in RULES.items():
        rule, created = SmsRule.objects.get_or_create(organization=organization, trigger=trigger,
            defaults={'template': template, 'enabled': trigger == 'birthday'})
        if trigger == 'birthday' and not created:
            SmsRule.objects.filter(pk=rule.pk, enabled=False, updated_by__isnull=True).update(enabled=True)


def queue(organization, branch, trigger, event_key, recipient, recipient_name, values, context=None, scheduled_at=None):
    rule = SmsRule.objects.filter(organization=organization, trigger=trigger, enabled=True).first()
    if not rule: return None
    detail = ''
    try:
        organization_name, branch_name = saved_identity(organization.pk, branch.pk if branch else None)
        text = render_message(rule.template, organization_name, branch_name, {'mobile': recipient, **values})
        mobile = normalize_mobile(str(recipient or ''))
    except ValidationError as error:
        text, mobile, detail = rule.template[:1000], str(recipient or '')[:30], '; '.join(error.messages)
    message, _ = SmsMessage.objects.get_or_create(organization=organization, event_key=event_key,
        defaults={'branch': branch, 'rule': rule, 'trigger': trigger, 'recipient': mobile, 'recipient_name': recipient_name,
                  'message': text, 'scheduled_at': (scheduled_at or timezone.now()) + timedelta(minutes=rule.delay_minutes),
                  'status': 'Failed' if detail else 'Pending', 'detail': detail, 'context': context or {}})
    return message


def queue_customer(customer):
    if customer.status == 'Active':
        queue(customer.organization, customer.branch, 'customer_registered', f'customer:{customer.pk}:registered',
              customer.mobile, customer.name, {'customer': customer.name, 'mobile': customer.mobile}, {'customer_id': customer.pk})


def queue_inquiry(inquiry):
    if inquiry.customer.status == 'Active':
        queue(inquiry.customer.organization, inquiry.branch, 'inquiry_registered', f'inquiry:{inquiry.pk}:registered',
              inquiry.customer.mobile, inquiry.customer.name, {'customer': inquiry.customer.name, 'inquiry': inquiry.pk}, {'customer_id': inquiry.customer_id})


def queue_sale(sale):
    if sale.customer.status == 'Active':
        queue(sale.organization, sale.branch, 'sale_recorded', f'sale:{sale.pk}:recorded', sale.customer.mobile,
              sale.customer.name, {'customer': sale.customer.name, 'reference': sale.reference, 'amount': sale.amount}, {'customer_id': sale.customer_id})


def queue_visit(activity):
    trigger = {'Showroom visit': 'showroom_visit', 'Site visit': 'site_visit'}.get(activity.activity_type)
    if trigger and activity.customer.status == 'Active':
        queue(activity.customer.organization, activity.branch, trigger, f'activity:{activity.pk}:visit',
              activity.customer.mobile, activity.customer.name, {'customer': activity.customer.name}, {'customer_id': activity.customer_id})


def work_notice(work, trigger, event_key, scheduled_at=None, recipient=None):
    employee = recipient or work.assigned_employee
    member = employee.pk == work.assigned_employee_id or work.assigned_employees.filter(pk=employee.pk).exists()
    return queue(work.organization, work.branch, trigger, event_key, employee.phone, str(employee),
                 {'employee': str(employee), 'customer': work.customer.name if work.customer_id else 'Internal task', 'title': work.title,
                  'project': work.project.name if work.project else '', 'due_at': timezone.localtime(work.due_at).strftime('%Y-%m-%d %H:%M')},
                 {'work_id': work.pk, 'assignee_id': work.assigned_employee_id,
                  'due_at': work.due_at.isoformat(), 'employee_id': employee.pk, 'work_participant_id': employee.pk if member else None,
                  **({'event_date': str(timezone.localdate(scheduled_at or timezone.now()))} if trigger == 'work_overdue' else {})}, scheduled_at)


def notify_work(work, trigger, event_key):
    employees = list(work.assigned_employees.all()) or [work.assigned_employee]
    for employee in employees: work_notice(work, trigger, f'{event_key}:employee:{employee.pk}', recipient=employee)


def queue_project(project, history_id):
    if project.assigned_employee_id:
        employee = project.assigned_employee
        queue(project.organization, project.branch, 'project_phase', f'project:{project.pk}:phase:{history_id}', employee.phone, str(employee),
              {'employee': str(employee), 'project': project.name, 'phase': project.stage.name if project.stage else ''},
              {'employee_id': employee.pk, 'project_id': project.pk, 'assignee_id': employee.pk})


def managers(branch):
    from .models import OrganizationAccess
    return Employee.objects.filter(
        user__is_active=True,
        user__organization_access__organization=branch.organization,
        user__organization_access__permission='manage_sms',
    ).filter(Q(user__organization_access__branch__isnull=True) | Q(user__organization_access__branch=branch)).distinct().select_related('user')


def generate_scheduled(now=None, heartbeat=None):
    now = now or timezone.now()
    local = timezone.localtime(now)
    today = local.date()
    existing_birthdays = SmsRule.objects.filter(trigger='birthday').values('organization_id')
    SmsRule.objects.bulk_create([
        SmsRule(organization_id=organization_id, trigger='birthday', enabled=True, template=RULES['birthday'][2])
        for organization_id in Organization.objects.exclude(pk__in=existing_birthdays).values_list('pk', flat=True)
    ], ignore_conflicts=True)
    SmsRule.objects.filter(trigger='birthday', enabled=False, updated_by__isnull=True).update(enabled=True)
    for rule in SmsRule.objects.filter(enabled=True, trigger__in=['birthday', 'joining_anniversary', 'followup_due', 'followup_overdue', 'work_overdue']).select_related('organization'):
        if heartbeat: heartbeat()
        send_at = timezone.make_aware(datetime.combine(today, time(rule.send_hour)))
        if rule.trigger in ('birthday', 'joining_anniversary'):
            field = 'date_of_birth' if rule.trigger == 'birthday' else 'joined_on'
            employees = Employee.objects.filter(user__branch__organization=rule.organization, user__branch__status='Active', user__is_active=True,
                **{field + '__month': today.month, field + '__day': today.day}).select_related('user__branch')
            for employee in employees:
                if heartbeat: heartbeat()
                if getattr(employee, field) >= today: continue
                queue(rule.organization, employee.user.branch, rule.trigger, f'{rule.trigger}:{employee.pk}:{today.year}', employee.phone, str(employee),
                      {'employee': str(employee)}, {'employee_id': employee.pk, 'event_date': str(today)}, send_at)
        if rule.trigger.startswith('followup_'):
            items = FollowUp.objects.filter(inquiry__customer__organization=rule.organization, status='Pending', assigned_employee__isnull=False,
                inquiry__customer__status='Active', inquiry__branch__status='Active', assigned_employee__user__is_active=True).select_related('inquiry__customer', 'inquiry__branch', 'assigned_employee__user')
            if rule.trigger == 'followup_due': items = items.filter(due_at__gte=now, due_at__lte=now + timedelta(minutes=rule.lead_minutes))
            else: items = items.filter(due_at__lt=now)
            for item in items:
                if heartbeat: heartbeat()
                recipients = [item.assigned_employee]
                if rule.trigger == 'followup_overdue': recipients += list(managers(item.inquiry.branch).exclude(pk=item.assigned_employee_id))
                for employee in recipients:
                    key = f'{rule.trigger}:{item.pk}:{item.due_at.isoformat()}:{item.assigned_employee_id}:{employee.pk}'
                    if rule.trigger == 'followup_overdue': key += f':{today}'
                    queue(rule.organization, item.inquiry.branch, rule.trigger, key, employee.phone, str(employee),
                          {'employee': str(employee), 'customer': item.inquiry.customer.name, 'due_at': timezone.localtime(item.due_at).strftime('%Y-%m-%d %H:%M')},
                          {'followup_id': item.pk, 'due_at': item.due_at.isoformat(), 'assignee_id': item.assigned_employee_id, 'employee_id': employee.pk,
                           **({'event_date': str(today)} if rule.trigger == 'followup_overdue' else {})},
                          send_at if rule.trigger == 'followup_overdue' else now)
        if rule.trigger == 'work_overdue':
            for item in WorkItem.objects.filter(organization=rule.organization, due_at__lt=now, branch__status='Active', customer__status='Active').exclude(status__in=['Submitted', 'Approved', 'Cancelled']).select_related('organization', 'branch', 'customer', 'project', 'assigned_employee__user'):
                if heartbeat: heartbeat()
                participants = list(item.assigned_employees.all()) or [item.assigned_employee]
                recipients = participants + list(managers(item.branch).exclude(pk__in=[e.pk for e in participants]))
                for employee in recipients:
                    work_notice(item, rule.trigger, f'work:{item.pk}:overdue:{item.due_at.isoformat()}:{item.assigned_employee_id}:{employee.pk}:{today}', send_at, employee)


def cancellation_reason(message, now=None):
    context = message.context
    now = now or timezone.now()
    if context.get('event_date') and context['event_date'] != str(timezone.localdate(now)):
        return 'The scheduled occasion has passed.'
    if message.branch_id:
        from .models import Branch
        if not Branch.objects.filter(pk=message.branch_id, status='Active').exists(): return 'Branch is inactive.'
    if message.rule_id and not SmsRule.objects.filter(pk=message.rule_id, enabled=True).exists(): return 'Automation rule is disabled.'
    if context.get('customer_id'):
        from .models import Customer
        customer = Customer.objects.filter(pk=context['customer_id'], organization=message.organization, status='Active').first()
        if not customer or customer.mobile != message.recipient: return 'Customer is inactive or their mobile changed.'
    if context.get('employee_id'):
        employee = Employee.objects.filter(pk=context['employee_id'], user__branch__organization=message.organization, user__branch__status='Active', user__is_active=True).first()
        if not employee: return 'Employee is inactive.'
        try:
            if normalize_mobile(employee.phone) != message.recipient: return 'Employee mobile changed.'
        except ValidationError: return 'Employee mobile is invalid.'
    if context.get('followup_id'):
        row = FollowUp.objects.filter(pk=context['followup_id'], status='Pending').first()
        if not row or row.due_at.isoformat() != context.get('due_at') or row.assigned_employee_id != context.get('assignee_id'):
            return 'Follow-up was completed, cancelled, reassigned or rescheduled.'
        if message.trigger == 'followup_due' and row.due_at < now: return 'The follow-up due time has passed.'
    if context.get('work_id'):
        row = WorkItem.objects.filter(pk=context['work_id']).first()
        closed = row and (row.status == 'Cancelled' or (message.trigger in ('work_assigned', 'work_overdue') and row.status in ('Submitted', 'Approved')))
        if not row or closed or row.assigned_employee_id != context.get('assignee_id') or row.due_at.isoformat() != context.get('due_at'):
            return 'Work was completed, cancelled, reassigned or rescheduled.'
        if context.get('work_participant_id') and row.assigned_employee_id != context['work_participant_id'] and not row.assigned_employees.filter(pk=context['work_participant_id']).exists():
            return 'Employee is no longer assigned to this work.'
        if message.trigger == 'work_returned' and row.status != 'Returned': return 'The correction request has already been acted on.'
    if context.get('project_id'):
        from .models import Project
        if not Project.objects.filter(pk=context['project_id'], assigned_employee_id=context.get('assignee_id')).exists(): return 'Project employee changed.'
    return ''


def quiet_until(organization, now):
    policy = SmsPolicy.objects.filter(organization=organization).first()
    start, end = (policy.quiet_start_hour, policy.quiet_end_hour) if policy else (20, 8)
    if policy and not policy.quiet_hours_enabled: return None
    local = timezone.localtime(now)
    quiet = start <= local.hour < end if start < end else local.hour >= start or local.hour < end
    if not quiet: return None
    day = local.date() + (timedelta(days=1) if start > end and local.hour >= start else timedelta())
    return timezone.make_aware(datetime.combine(day, time(end)))


def eligible_messages(now):
    return SmsMessage.objects.filter(status='Pending', scheduled_at__lte=now,
        organization__sms_gateway__enabled=True).exclude(organization__sms_gateway__encrypted_token='').filter(
        Q(organization__smspolicy__isnull=True) | Q(organization__smspolicy__queue_paused=False)).filter(
        Q(campaign__isnull=True) | Q(campaign__paused=False))


def dispatch_pending(now=None, limit=100, heartbeat=None, should_stop=None):
    now = now or timezone.now()
    # An interrupted send may have reached the provider. Such messages must not be retried.
    SmsMessage.objects.filter(status='Sending', claimed_at__lt=now - timedelta(minutes=10)).update(
        status='Unknown', retryable=False, detail='Worker stopped during sending. Check provider history before sending again.', processed_at=now)
    eligible = eligible_messages(now)
    # Reserve room for due automation so a large manual campaign cannot block reminders.
    reserved = list(eligible.filter(rule__isnull=False).order_by('scheduled_at', 'pk').values_list('pk', flat=True)[:max(1, limit // 4)])
    ids = reserved + list(eligible.exclude(pk__in=reserved).order_by('scheduled_at', 'pk').values_list('pk', flat=True)[:max(0, limit - len(reserved))])
    groups = {}
    candidates = {m.pk: m for m in SmsMessage.objects.filter(pk__in=ids).select_related('organization', 'branch', 'rule', 'campaign')}
    for pk in ids:
        message = candidates[pk]
        key = ('campaign', message.campaign_id, message.message) if message.campaign_id else ('single', message.pk)
        groups.setdefault(key, []).append(message)
    processed = 0
    for messages in groups.values():
        for offset in range(0, len(messages), 50):
            if should_stop and should_stop(): return processed
            batch = messages[offset:offset + 50]
            ready = []
            for message in batch:
                if heartbeat: heartbeat()
                with transaction.atomic():
                    if not eligible_messages(now).filter(pk=message.pk).update(status='Sending', claimed_at=now): continue
                reason = cancellation_reason(message, now)
                if reason:
                    SmsMessage.objects.filter(pk=message.pk).update(status='Cancelled', detail=reason, retryable=False, processed_at=now)
                    processed += 1
                    continue
                resume = quiet_until(message.organization, now)
                if resume:
                    SmsMessage.objects.filter(pk=message.pk).update(status='Pending', scheduled_at=resume, detail='Scheduled after organization quiet hours.')
                    continue
                ready.append(message)
            if not ready: continue
            first = ready[0]
            # Recheck pause/gateway controls immediately before the provider request.
            policy = SmsPolicy.objects.filter(organization=first.organization).first()
            paused = bool(policy and policy.queue_paused)
            if first.campaign_id:
                from .models import SmsCampaign
                paused = paused or SmsCampaign.objects.filter(pk=first.campaign_id, paused=True).exists()
            gateway = SmsGateway.objects.filter(organization=first.organization, enabled=True).first()
            batch_ids = [m.pk for m in ready]
            if paused or not gateway or not gateway.sender_id or not gateway.encrypted_token:
                SmsMessage.objects.filter(pk__in=batch_ids).update(status='Pending', detail='Queue paused.' if paused else 'Waiting for an enabled SMS gateway.')
                continue
            status, detail, retryable, sms_count = 'Queued', 'Provider accepted the message. Handset delivery is not confirmed.', False, None
            try:
                token = sparrow.decrypt_token(gateway.encrypted_token)
                if heartbeat: heartbeat()
                if not SmsGateway.objects.filter(pk=gateway.pk, enabled=True, encrypted_token=gateway.encrypted_token, sender_id=gateway.sender_id).exists():
                    SmsMessage.objects.filter(pk__in=batch_ids).update(status='Pending', detail='Live SMS was disabled or gateway settings changed before sending.')
                    continue
                SmsMessage.objects.filter(pk__in=batch_ids).update(attempts=F('attempts') + 1, retryable=False)
                count = sparrow.send(token, gateway.sender_id, ','.join(m.recipient for m in ready), first.message)
                if count < len(ready):
                    raise sparrow.ProviderError('Provider accepted fewer messages than this batch. Check provider history before sending again.', uncertain=True)
                sms_count = count // len(ready) if count % len(ready) == 0 else None
            except sparrow.CredentialsError as error:
                status, detail, retryable = 'Failed', str(error), True
            except sparrow.ProviderError as error:
                status, detail, retryable = ('Unknown' if error.uncertain else 'Failed'), error.detail, not error.uncertain
            except Exception:
                status, detail = 'Unknown', 'Unexpected sending interruption. Check provider history before sending again.'
            SmsMessage.objects.filter(pk__in=batch_ids).update(status=status, detail=detail, sender_id=gateway.sender_id,
                sms_count=sms_count, retryable=retryable, processed_at=now)
            processed += len(ready)
            if heartbeat: heartbeat()
    return processed
