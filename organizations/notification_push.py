"""Bounded, durable Web Push dispatch from the existing supervised worker."""
import json
import logging
from datetime import timedelta
from django.conf import settings
from django.db.models import F
from django.utils import timezone
from .models import NotificationDelivery
from .notification_api import push_configured
from .models import WorkItem, FollowUp

log = logging.getLogger(__name__)


def push_payload(notice):
    # Web Push has a small encrypted payload budget; preserve Unicode and keep
    # the complete details in the inbox rather than failing long Nepali alerts.
    title = notice.title.encode('utf-8')[:600].decode('utf-8', 'ignore')
    body = notice.body.encode('utf-8')[:2200].decode('utf-8', 'ignore')
    if body != notice.body: body += '…'
    return json.dumps({'id': notice.pk, 'title': title, 'body': body, 'url': notice.url}, ensure_ascii=False)


def reminder_current(notice, now):
    if notice.kind not in ('work_due', 'work_overdue', 'followup_due', 'followup_overdue'): return True
    try: record_id = int(notice.event_key.split(':', 2)[1])
    except (ValueError, IndexError): return False
    work = notice.kind.startswith('work_')
    if work:
        row = WorkItem.objects.filter(pk=record_id, organization=notice.organization).exclude(status__in=['Submitted','Approved','Cancelled']).first()
    else:
        row = FollowUp.objects.filter(pk=record_id, inquiry__customer__organization=notice.organization, status='Pending').first()
    if not row or not notice.event_key.startswith(f'{"work" if work else "followup"}-reminder:{record_id}:{row.due_at.isoformat()}:'): return False
    if work and not (row.assigned_employee.user_id == notice.recipient_id or row.assigned_employees.filter(user_id=notice.recipient_id).exists()):
        from .notifications import supervisors
        if not supervisors(row.branch).filter(pk=notice.recipient_id).exists(): return False
    return row.due_at < now if notice.kind.endswith('overdue') else now <= row.due_at <= now+timedelta(minutes=30)


def dispatch_push(limit=100, heartbeat=None, should_stop=None):
    if not push_configured(): return 0
    from pywebpush import webpush, WebPushException
    now = timezone.now()
    # Stale claims are recoverable. Browser tags collapse duplicate delivery after a crash.
    NotificationDelivery.objects.filter(status='Sending', next_attempt_at__lt=now).update(status='Pending')
    ids = list(NotificationDelivery.objects.filter(status='Pending', next_attempt_at__lte=now).order_by('pk').values_list('pk', flat=True)[:limit])
    count = 0
    for pk in ids:
        if should_stop and should_stop(): break
        if heartbeat: heartbeat()
        if not NotificationDelivery.objects.filter(pk=pk, status='Pending').update(status='Sending', attempts=F('attempts')+1, next_attempt_at=now+timedelta(minutes=5)): continue
        row = NotificationDelivery.objects.select_related('notification__recipient', 'notification__organization', 'subscription').filter(pk=pk).first()
        if not row: continue
        notice, user = row.notification, row.notification.recipient
        active = user.is_active and (notice.organization.owner_id == user.pk and user.is_organization_user or
            user.branch_id and user.branch.organization_id == notice.organization_id and user.branch.status == 'Active')
        if not active or row.subscription.user_id != user.pk or notice.read_at or notice.created_at < now-timedelta(days=1) or not reminder_current(notice, now):
            NotificationDelivery.objects.filter(pk=pk).update(status='Skipped', detail='Read, expired or access changed.')
            continue
        try:
            webpush(subscription_info=row.subscription.subscription,
                data=push_payload(notice),
                vapid_private_key=settings.WEBPUSH_PRIVATE_KEY, vapid_claims={'sub': settings.WEBPUSH_SUBJECT},
                ttl=86400, timeout=10)
            NotificationDelivery.objects.filter(pk=pk).update(status='Sent', detail='')
            count += 1
        except WebPushException as error:
            code = getattr(error.response, 'status_code', None)
            if code in (404, 410):
                row.subscription.delete()
                continue
            retry = (code is None or code == 429 or code >= 500) and row.attempts < 5
            NotificationDelivery.objects.filter(pk=pk).update(status='Pending' if retry else 'Failed',
                next_attempt_at=timezone.now()+timedelta(minutes=min(60, 2**row.attempts)), detail=f'Push service error ({code or "network"}).')
        except Exception:
            log.exception('Push dispatch failed for delivery %s', pk)
            NotificationDelivery.objects.filter(pk=pk).update(status='Pending' if row.attempts < 5 else 'Failed',
                next_attempt_at=timezone.now()+timedelta(minutes=5), detail='Push configuration or transport error.')
    return count
