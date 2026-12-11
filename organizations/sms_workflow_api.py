import hashlib
import json
from django import forms
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import SmsRule, SmsMessage, SmsPolicy
from .sms_automation import RULES, PLACEHOLDERS, seed_rules, validate_template
from .customer_api import normalize_mobile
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
    request.scope.require_owner()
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
    request.scope.require_owner()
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
    return {key: getattr(row, key) for key in ['id', 'trigger', 'recipient', 'recipient_name', 'message', 'scheduled_at', 'status', 'detail', 'sender_id', 'sms_count', 'created_at', 'processed_at']}


@endpoint(['GET', 'POST'])
def messages(request):
    scope = request.scope
    scope.require_owner()
    if request.method == 'GET':
        result = dates(request, filtered_branch(request, SmsMessage.objects.filter(organization=scope.organization), 'branch_id'), 'created_at__date')
        for key in ('status', 'trigger'):
            if request.GET.get(key) and request.GET[key] != 'all': result = result.filter(**{key: request.GET[key]})
        if request.GET.get('search'):
            q = request.GET['search']
            result = result.filter(Q(recipient__icontains=q) | Q(recipient_name__icontains=q) | Q(message__icontains=q))
        if request.GET.get('format'):
            return export_response(request, 'SMS messages', ['Recipient', 'Name', 'Event', 'Message', 'Scheduled', 'Status', 'Detail', 'Processed'],
                ((r.recipient, r.recipient_name, r.trigger, r.message, r.scheduled_at, r.status, r.detail, r.processed_at) for r in result))
        return paginate(request, result, message_data)
    data = body(request)
    request_id = forms.UUIDField().clean(data.get('request_id'))
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    previous = SmsMessage.objects.filter(organization=scope.organization, event_key__startswith=f'manual:{request_id}:')
    if previous.exists():
        if previous.first().context.get('fingerprint') != digest: raise InvalidRequest('This message reference was used with different details.')
        return JsonResponse({'created': previous.count(), 'ids': list(previous.values_list('pk', flat=True))})
    text = forms.CharField(max_length=1000).clean(data.get('message'))
    recipients = data.get('recipients')
    if not isinstance(recipients, list) or not 1 <= len(recipients) <= 100: raise InvalidRequest('Choose 1-100 recipients.')
    # Validate the entire batch before storing any messages.
    mobiles = sorted(set(normalize_mobile(str(mobile)) for mobile in recipients))
    scheduled_at = forms.DateTimeField(required=False).clean(data.get('scheduled_at')) or timezone.now()
    if data.get('scheduled_at') and scheduled_at < timezone.now(): raise InvalidRequest('Choose a future scheduled time.')
    with transaction.atomic():
        created = [SmsMessage.objects.create(organization=scope.organization, branch=None, event_key=f'manual:{request_id}:{mobile}', trigger='manual',
            recipient=mobile, message=text, scheduled_at=scheduled_at, requested_by=request.user, context={'fingerprint': digest}) for mobile in mobiles]
    return JsonResponse({'created': len(created), 'ids': [r.pk for r in created]}, status=201)


@endpoint(['POST'])
def message_action(request, pk):
    request.scope.require_owner()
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
