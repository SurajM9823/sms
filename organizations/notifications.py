"""Persistent inbox and post-commit live delivery, independent of SMS settings."""
import logging
from datetime import timedelta
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from .models import Notification, NotificationDelivery, PushSubscription, User, WorkItem, FollowUp, SmsMessage

log = logging.getLogger(__name__)


def serialize(row):
    url = row.url
    if row.organization.group_id:
        from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query))
        query['workspace_organization'] = str(row.organization_id)
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    return {'id': row.pk, 'kind': row.kind, 'title': row.title, 'body': row.body,
            'url': url, 'organization_id': row.organization_id, 'created_at': row.created_at.isoformat(),
            'read_at': row.read_at.isoformat() if row.read_at else None}


def supervisors(branch):
    return User.objects.filter(Q(pk=branch.organization.owner_id, is_organization_user=True) |
        Q(branch=branch, role__organization=branch.organization, role__can_manage_users=True) |
        Q(group_memberships__group_id=branch.organization.group_id, group_memberships__role='admin', group_memberships__group_id__isnull=False) |
        Q(organization_access__organization=branch.organization, organization_access__role='admin') |
        Q(organization_access__organization=branch.organization, organization_access__branch=branch, organization_access__role='manager'), is_active=True).distinct()


@transaction.atomic
def emit(organization, recipients, key, kind, title, body, url, actor_id=None):
    if not url.startswith('/') or url.startswith('//'): raise ValueError('Notification URL must be internal.')
    # Validate tenant and active branch again, including callers using explicit IDs.
    ids = [getattr(u, 'pk', u) for u in recipients]
    users = User.objects.filter(pk__in=ids, is_active=True).filter(
        Q(pk=organization.owner_id, is_organization_user=True) |
        Q(branch__organization=organization, branch__status='Active') |
        Q(group_memberships__group_id=organization.group_id, group_memberships__group_id__isnull=False) |
        Q(organization_access__organization=organization, organization_access__branch__isnull=True) |
        Q(organization_access__organization=organization, organization_access__branch__status='Active')).distinct()
    for user in users:
        if user.pk == actor_id: continue
        row, created = Notification.objects.get_or_create(recipient=user, event_key=key[:220],
            defaults={'organization': organization, 'kind': kind, 'title': title[:200], 'body': body[:2000], 'url': url})
        if not created: continue
        NotificationDelivery.objects.bulk_create([
            NotificationDelivery(notification=row, subscription=sub)
            for sub in PushSubscription.objects.filter(user=user)], ignore_conflicts=True)
        transaction.on_commit(lambda row=row: broadcast(row))


def broadcast(row):
    try:
        layer = get_channel_layer()
        if layer:
            async_to_sync(layer.group_send)(f'chat_user_{row.recipient_id}',
                {'type': 'chat.notification', 'organization_id': row.organization_id,
                 'payload': {'type': 'notification.created', 'notification': serialize(row)}})
    except Exception:
        # Inbox and durable push outbox survive a temporarily unavailable Redis.
        log.exception('Notification live delivery unavailable for notification %s', row.pk)


def generate_reminders(now=None, heartbeat=None):
    now = now or timezone.now()
    today = str(timezone.localdate(now))
    for message in SmsMessage.objects.filter(status__in=['Failed', 'Unknown'], created_at__gte=now-timedelta(days=1)).select_related('organization'):
        if heartbeat: heartbeat()
        emit(message.organization, [message.organization.owner_id], f'sms-problem:{message.pk}:{message.status}:{message.attempts}',
            'sms_problem', f'SMS {message.status.lower()}: {message.recipient_name or "recipient"}',
            f'{message.trigger}\n{message.detail}', '/sms/history')
    for work in WorkItem.objects.filter(
        due_at__lte=now + timedelta(minutes=30), branch__status='Active'
    ).exclude(status__in=['Submitted', 'Approved', 'Cancelled']).select_related(
        'organization', 'branch__organization', 'customer', 'assigned_employee__user'
    ):
        if heartbeat: heartbeat()
        overdue = work.due_at < now
        recipients = [e.user for e in work.assigned_employees.select_related('user')] or [work.assigned_employee.user]
        if overdue: recipients += list(supervisors(work.branch))
        due = timezone.localtime(work.due_at).strftime('%d %b %Y, %H:%M')
        emit(work.organization, recipients, f'work-reminder:{work.pk}:{work.due_at.isoformat()}:{"late:"+today if overdue else "due"}',
            'work_overdue' if overdue else 'work_due', f'Work {"overdue" if overdue else "due soon"}: {work.title}',
            f'{work.customer.name if work.customer_id else "Internal task"} · {work.branch.name}\nDue: {due}\nStatus: {work.status}', f'/work/{work.pk}')
    for item in FollowUp.objects.filter(status='Pending', due_at__lte=now + timedelta(minutes=30),
            inquiry__branch__status='Active', inquiry__customer__status='Active').select_related(
                'inquiry__customer__organization', 'inquiry__branch__organization', 'assigned_employee__user'):
        if heartbeat: heartbeat()
        overdue = item.due_at < now
        recipients = [item.assigned_employee.user] if item.assigned_employee_id else list(supervisors(item.inquiry.branch))
        if overdue: recipients += list(supervisors(item.inquiry.branch))
        emit(item.inquiry.customer.organization, recipients,
            f'followup-reminder:{item.pk}:{item.due_at.isoformat()}:{"late:"+today if overdue else "due"}',
            'followup_overdue' if overdue else 'followup_due', f'Follow-up {"overdue" if overdue else "due soon"}: {item.action}',
            f'{item.inquiry.customer.name} · {item.inquiry.branch.name}\nDue: {timezone.localtime(item.due_at).strftime("%d %b %Y, %H:%M")}\n{item.notes}',
            f'/customers/{item.inquiry.customer_id}/followups')
