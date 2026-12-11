"""One renewable database lease coordinates supervised SMS worker processes."""
import time
import uuid
from datetime import timedelta
from django.db.models import Q
from django.utils import timezone
from .models import SmsWorkerState
from .sms_automation import generate_scheduled, dispatch_pending


def run_cycle(limit=100, generate_only=False, should_stop=None):
    now = timezone.now()
    state, _ = SmsWorkerState.objects.get_or_create(pk='main')
    owner = str(uuid.uuid4())
    available = Q(lease_until__isnull=True) | Q(lease_until__lt=now)
    if not SmsWorkerState.objects.filter(available, pk='main').update(lease_owner=owner, lease_until=now + timedelta(seconds=90), heartbeat_at=now, last_error=''):
        return None
    last_renewal = time.monotonic()

    def heartbeat(force=False):
        nonlocal last_renewal
        if not force and time.monotonic() - last_renewal < 5: return
        current = timezone.now()
        if not SmsWorkerState.objects.filter(pk='main', lease_owner=owner).update(heartbeat_at=current, lease_until=current + timedelta(seconds=90)):
            raise RuntimeError('SMS worker lease was lost.')
        last_renewal = time.monotonic()

    try:
        if generate_only or not state.last_generated_at or state.last_generated_at <= now - timedelta(seconds=30):
            from .notifications import generate_reminders
            generate_reminders(heartbeat=heartbeat)
            generate_scheduled(heartbeat=heartbeat)
            SmsWorkerState.objects.filter(pk='main', lease_owner=owner).update(last_generated_at=timezone.now())
        heartbeat(True)
        if not generate_only:
            from .notification_push import dispatch_push
            dispatch_push(limit=min(limit, 20), heartbeat=heartbeat, should_stop=should_stop)
        count = 0 if generate_only else dispatch_pending(limit=limit, heartbeat=heartbeat, should_stop=should_stop)
        SmsWorkerState.objects.filter(pk='main', lease_owner=owner).update(last_finished_at=timezone.now())
        return count
    except Exception:
        SmsWorkerState.objects.filter(pk='main', lease_owner=owner).update(last_error='The SMS worker encountered an error. Check server logs.')
        raise
    finally:
        SmsWorkerState.objects.filter(pk='main', lease_owner=owner).update(lease_owner='', lease_until=None, heartbeat_at=timezone.now())
