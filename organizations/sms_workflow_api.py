import json
from django import forms
from django.db.models import Q, Count
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import SmsRule, SmsMessage, SmsPolicy, SmsCampaign, SmsGateway, SmsWorkerState
from .sms_campaigns import create_campaign, resolve_audience, selected_branch
from .sms_automation import RULES, PLACEHOLDERS, seed_rules, validate_template
from .workspace_api import endpoint, body, valid, paginate, dates, filtered_branch, InvalidRequest
from .workspace_exports import export_response


class RuleForm(forms.ModelForm):
    delay_minutes = forms.IntegerField(min_value=0, max_value=43200)
    lead_minutes = forms.IntegerField(min_value=1, max_value=10080)
    send_hour = forms.IntegerField(min_value=0, max_value=23)

    class Meta:
        model = SmsRule
        fields = ['enabled', 'template', 'delay_minutes', 'lead_minutes', 'send_hour']

    def clean_template(self):
        text = self.cleaned_data['template']
        validate_template(text)
        return text


def rule_data(rule):
    label, audience, _ = RULES[rule.trigger]
    return {'trigger': rule.trigger, 'label': label, 'audience': audience,
            **{key: getattr(rule, key) for key in RuleForm.Meta.fields}}


@endpoint(['GET', 'PATCH'])
def rules(request):
    request.scope.require_permission('manage_sms', organization=True)
    seed_rules(request.scope.organization)
    if request.method == 'PATCH':
        data = body(request)
        if data.get('trigger') not in RULES: raise InvalidRequest('Choose a supported SMS event.')
        row = SmsRule.objects.get(organization=request.scope.organization, trigger=data['trigger'])
        form = valid(RuleForm({**{key: getattr(row, key) for key in RuleForm.Meta.fields}, **data}, instance=row))
        row = form.save(commit=False)
        row.updated_by = request.user
        row.save()
    return JsonResponse({'results': [rule_data(row) for row in SmsRule.objects.filter(organization=request.scope.organization, trigger__in=RULES)], 'placeholders': PLACEHOLDERS, 'timezone': timezone.get_current_timezone_name()})


@endpoint(['GET', 'PATCH'])
def policy(request):
    request.scope.require_permission('manage_sms', organization=True)
    row, _ = SmsPolicy.objects.get_or_create(organization=request.scope.organization)
    if request.method == 'PATCH':
        data = body(request)
        for key in ('quiet_start_hour', 'quiet_end_hour'):
            if key in data: setattr(row, key, forms.IntegerField(min_value=0, max_value=23).clean(data[key]))
        if 'quiet_hours_enabled' in data:
            if not isinstance(data['quiet_hours_enabled'], bool): raise InvalidRequest('Quiet hours enabled must be true or false.')
            row.quiet_hours_enabled = data['quiet_hours_enabled']
        if row.quiet_hours_enabled and row.quiet_start_hour == row.quiet_end_hour: raise InvalidRequest('Quiet hours must have different start and end hours.')
        row.updated_by = request.user
        row.save()
    return JsonResponse({'quiet_hours_enabled': row.quiet_hours_enabled, 'quiet_start_hour': row.quiet_start_hour,
                         'quiet_end_hour': row.quiet_end_hour, 'timezone': timezone.get_current_timezone_name()})


def message_data(row):
    return {'branch': row.branch.name if row.branch else '', **{key: getattr(row, key) for key in ['id', 'campaign_id', 'trigger', 'recipient', 'recipient_name', 'message', 'scheduled_at', 'status', 'detail', 'sender_id', 'sms_count', 'created_at', 'processed_at', 'attempts', 'retryable']}}


@endpoint(['GET', 'POST'])
def messages(request):
    scope = request.scope
    scope.require_permission('manage_sms', organization=True)
    if request.method == 'GET':
        result = dates(request, filtered_branch(request, SmsMessage.objects.filter(organization=scope.organization).select_related('branch'), 'branch_id'), 'created_at__date')
        for key in ('status', 'trigger'):
            if request.GET.get(key) and request.GET[key] != 'all': result = result.filter(**{key: request.GET[key]})
        if request.GET.get('campaign'):
            result = result.filter(campaign_id=forms.IntegerField(min_value=1).clean(request.GET['campaign']))
        if request.GET.get('search'):
            q = request.GET['search']
            result = result.filter(Q(recipient__icontains=q) | Q(recipient_name__icontains=q) | Q(message__icontains=q))
        result = result.order_by('-created_at', '-pk')
        if request.GET.get('format'):
            return export_response(request, 'SMS messages', ['Recipient', 'Name', 'Event', 'Message', 'Scheduled', 'Status', 'Detail', 'Processed'],
                ((r.recipient, r.recipient_name, r.trigger, r.message, r.scheduled_at, r.status, r.detail, r.processed_at) for r in result))
        summary = {row['status']: row['total'] for row in result.order_by().values('status').annotate(total=Count('pk'))}
        response = paginate(request, result, message_data)
        payload = json.loads(response.content)
        payload['summary'] = summary
        return JsonResponse(payload)
    result, created = create_campaign(scope, request.user, body(request))
    return JsonResponse(result, status=201 if created else 200)


@endpoint(['POST'])
def message_action(request, pk):
    request.scope.require_permission('manage_sms', organization=True)
    row = get_object_or_404(SmsMessage, organization=request.scope.organization, pk=pk)
    data = body(request)
    if data.get('action') == 'cancel': updates = {'status': 'Cancelled', 'detail': 'Cancelled by organization owner.'}
    elif data.get('action') == 'reschedule':
        value = forms.DateTimeField().clean(data.get('scheduled_at'))
        if value <= timezone.now(): raise InvalidRequest('Choose a future scheduled time.')
        updates = {'scheduled_at': value, 'detail': 'Rescheduled by organization owner.'}
    else: raise InvalidRequest('Choose cancel or reschedule.')
    if not SmsMessage.objects.filter(pk=row.pk, status='Pending').update(**updates): raise InvalidRequest('Only pending messages can be changed. Refresh the history.')
    row.refresh_from_db()
    return JsonResponse(message_data(row))


@endpoint(['GET'])
def audience(request):
    request.scope.require_permission('manage_sms', organization=True)
    recipients, skipped = resolve_audience(request.scope, request.GET.get('audience', 'all_people'), selected_branch(request.scope, request.GET.get('branch')))
    return JsonResponse({'count': len(recipients), 'skipped': skipped})


@endpoint(['GET'])
def queue_status(request):
    from datetime import timedelta
    from .sms_api import credentials
    request.scope.require_permission('manage_sms', organization=True)
    scope = request.scope
    policy, _ = SmsPolicy.objects.get_or_create(organization=scope.organization)
    gateway = SmsGateway.objects.filter(organization=scope.organization).first()
    gateway_error = ''
    ready = bool(gateway and gateway.enabled and gateway.sender_id and gateway.encrypted_token)
    if ready:
        try: credentials(gateway)
        except InvalidRequest as error: ready, gateway_error = False, error.message
    worker = SmsWorkerState.objects.filter(pk='main').first()
    online = bool(worker and not worker.last_error and worker.heartbeat_at and worker.heartbeat_at >= timezone.now() - timedelta(seconds=120))
    queryset = SmsMessage.objects.filter(organization=scope.organization)
    counts = {row['status']: row['total'] for row in queryset.values('status').annotate(total=Count('pk'))}
    campaigns = SmsCampaign.objects.filter(organization=scope.organization)
    if request.GET.get('campaign'):
        campaign_id = forms.IntegerField(min_value=1).clean(request.GET['campaign'])
        campaigns = campaigns.filter(pk=campaign_id)
    latest = []
    for campaign in campaigns[:10]:
        latest.append({'id': campaign.pk, 'audience': campaign.audience, 'recipients': campaign.recipient_count,
            'skipped': campaign.skipped_count, 'paused': campaign.paused, 'scheduled_at': campaign.scheduled_at,
            'counts': {r['status']: r['total'] for r in campaign.messages.values('status').annotate(total=Count('pk'))}})
    return JsonResponse({'paused': policy.queue_paused, 'counts': counts,
        'due': queryset.filter(status='Pending', scheduled_at__lte=timezone.now()).count(),
        'gateway': {'ready': ready, 'enabled': bool(gateway and gateway.enabled), 'has_token': bool(gateway and gateway.encrypted_token), 'error': gateway_error},
        'worker': {'online': online, 'heartbeat_at': worker.heartbeat_at if worker else None,
                   'error': worker.last_error if worker else ''}, 'campaigns': latest})


@endpoint(['POST'])
def queue_action(request):
    scope = request.scope
    scope.require_permission('manage_sms', organization=True)
    data = body(request)
    action = data.get('action')
    campaign = None
    if data.get('campaign'):
        campaign = get_object_or_404(SmsCampaign, organization=scope.organization,
            pk=forms.IntegerField(min_value=1).clean(data['campaign']))
    if action in ('pause', 'resume'):
        if campaign:
            SmsCampaign.objects.filter(pk=campaign.pk).update(paused=action == 'pause')
        else:
            policy, _ = SmsPolicy.objects.get_or_create(organization=scope.organization)
            policy.queue_paused = action == 'pause'; policy.save(update_fields=['queue_paused', 'updated_at'])
        return JsonResponse({'paused': action == 'pause'})
    queryset = SmsMessage.objects.filter(organization=scope.organization)
    if campaign: queryset = queryset.filter(campaign=campaign)
    ids = data.get('ids')
    if ids is not None:
        if not isinstance(ids, list) or not 1 <= len(ids) <= 1000: raise InvalidRequest('Select 1-1000 messages.')
        ids = set(forms.IntegerField(min_value=1).clean(value) for value in ids)
        if queryset.filter(pk__in=ids).count() != len(ids): raise InvalidRequest('Choose messages belonging to this organization and campaign.')
        queryset = queryset.filter(pk__in=ids)
    if action == 'cancel_pending':
        changed = queryset.filter(status='Pending').update(status='Cancelled', detail='Cancelled by organization owner.')
    elif action == 'retry_failed':
        changed = queryset.filter(status='Failed', retryable=True).update(status='Pending', retryable=False,
            scheduled_at=timezone.now(), detail='Retry requested by organization owner.', processed_at=None, claimed_at=None)
    else: raise InvalidRequest('Choose pause, resume, cancel_pending or retry_failed.')
    return JsonResponse({'changed': changed})
