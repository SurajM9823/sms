"""Resolve a tenant-scoped audience and persist an idempotent campaign snapshot."""
import hashlib
import json
from django import forms
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from .models import Customer, Employee, SmsCampaign, SmsMessage, Branch
from .sms_rendering import saved_identity, render_message, validate_template
from .customer_api import normalize_mobile
from .workspace_api import InvalidRequest, integer

AUDIENCES = ('selected', 'all_customers', 'all_employees', 'all_people')
MAX_RECIPIENTS = 50000


def resolve_audience(scope, audience, branch=None, recipients=None):
    if audience not in AUDIENCES: raise InvalidRequest('Choose selected recipients, all customers, all employees or everyone.')
    result = {}
    skipped = 0
    if audience == 'selected':
        if not isinstance(recipients, list) or not 1 <= len(recipients) <= MAX_RECIPIENTS:
            raise InvalidRequest(f'Choose 1-{MAX_RECIPIENTS} recipients.')
        for value in recipients:
            mobile = normalize_mobile(str(value))
            result.setdefault(mobile, {'recipient': mobile, 'recipient_name': '', 'branch_id': branch.pk if branch else None, 'context': {}})
        # Resolve known selected contacts on the server for accurate names/branch branding.
        for customer in Customer.objects.filter(organization=scope.organization, status='Active', mobile__in=result):
            result[customer.mobile].update(recipient_name=customer.name, context={'customer_id': customer.pk},
                branch_id=branch.pk if branch else customer.branch_id)
        for employee in Employee.objects.filter(user__branch__organization=scope.organization, user__is_active=True).select_related('user'):
            try: mobile = normalize_mobile(employee.phone)
            except ValidationError: continue
            if mobile in result and not result[mobile]['recipient_name']:
                result[mobile].update(recipient_name=str(employee), context={'employee_id': employee.pk},
                    branch_id=branch.pk if branch else employee.user.branch_id)
        return list(result.values()), skipped
    customers = Customer.objects.filter(organization=scope.organization, status='Active', branch__status='Active').select_related('branch')
    employees = Employee.objects.filter(user__branch__organization=scope.organization, user__is_active=True, user__branch__status='Active').select_related('user__branch')
    if branch:
        customers = customers.filter(branch=branch)
        employees = employees.filter(user__branch=branch)
    sources = []
    if audience in ('all_customers', 'all_people'): sources.append(('customer', customers))
    if audience in ('all_employees', 'all_people'): sources.append(('employee', employees))
    for kind, queryset in sources:
        for record in queryset.iterator(chunk_size=500):
            try: mobile = normalize_mobile(record.mobile if kind == 'customer' else record.phone)
            except ValidationError:
                skipped += 1
                continue
            result.setdefault(mobile, {'recipient': mobile, 'recipient_name': record.name if kind == 'customer' else str(record),
                'branch_id': record.branch_id if kind == 'customer' else record.user.branch_id,
                'context': {f'{kind}_id': record.pk}})
            if len(result) > MAX_RECIPIENTS: raise InvalidRequest(f'This audience exceeds {MAX_RECIPIENTS} unique numbers. Choose a branch to split it.')
    return list(result.values()), skipped


def selected_branch(scope, value):
    if value in (None, '', 'all'): return None
    branch = scope.branches.filter(pk=integer(value, 'branch'), status='Active').first()
    if not branch: raise InvalidRequest('Choose an active branch in your organization.')
    return branch


def campaign_result(campaign):
    return {'created': campaign.recipient_count, 'campaign_id': campaign.pk, 'skipped': campaign.skipped_count,
            'ids': list(campaign.messages.order_by('pk').values_list('pk', flat=True)[:100])}


def create_campaign(scope, user, data):
    request_id = forms.UUIDField().clean(data.get('request_id'))
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    previous = SmsCampaign.objects.filter(organization=scope.organization, request_id=request_id).first()
    if previous:
        if previous.request_fingerprint != digest or previous.created_by_id != user.pk:
            raise InvalidRequest('This message reference was used with different details.')
        return campaign_result(previous), False
    # Compatibility for batches created before campaign records were introduced.
    old = SmsMessage.objects.filter(organization=scope.organization, event_key__startswith=f'manual:{request_id}:')
    if old.exists():
        if old.first().context.get('fingerprint') != digest: raise InvalidRequest('This message reference was used with different details.')
        return {'created': old.count(), 'ids': list(old.values_list('pk', flat=True)[:100])}, False
    text = forms.CharField(max_length=1000).clean(data.get('message'))
    validate_template(text)
    if any(token in text for token in ('{amount}', '{reference}', '{reference_number}')):
        raise InvalidRequest('Sale placeholders {amount}, {reference} and {reference_number} need a sale record. Use the sale-recorded automation for personalized values, or replace them with fixed text in a bulk campaign.')
    audience = data.get('audience', 'selected')
    branch = selected_branch(scope, data.get('branch'))
    scheduled_at = forms.DateTimeField(required=False).clean(data.get('scheduled_at')) or timezone.now()
    if data.get('scheduled_at') and scheduled_at < timezone.now(): raise InvalidRequest('Choose a future scheduled time.')
    recipients, skipped = resolve_audience(scope, audience, branch, data.get('recipients'))
    if not recipients: raise InvalidRequest('There are no active recipients with valid mobile numbers in this audience.')
    organization_name, _ = saved_identity(scope.organization.pk)
    branch_names = dict(Branch.objects.filter(organization=scope.organization).values_list('pk', 'name'))
    campaign_date = timezone.localtime(scheduled_at).date().isoformat()
    # Validate all rendered messages before saving the campaign or any recipient rows.
    for recipient in recipients:
        context = recipient['context']
        recipient['message'] = render_message(text, organization_name, branch_names.get(recipient['branch_id'], ''),
            {'recipient_name': recipient['recipient_name'], 'mobile': recipient['recipient'],
             'customer': recipient['recipient_name'] if context.get('customer_id') else '',
             'customer_name': recipient['recipient_name'] if context.get('customer_id') else '',
             'employee': recipient['recipient_name'] if context.get('employee_id') else '',
             'employee_name': recipient['recipient_name'] if context.get('employee_id') else '',
             'date': campaign_date})
    try:
        with transaction.atomic():
            campaign = SmsCampaign.objects.create(organization=scope.organization, branch=branch, request_id=request_id,
                request_fingerprint=digest, audience=audience, message=text, scheduled_at=scheduled_at,
                recipient_count=len(recipients), skipped_count=skipped, created_by=user)
            SmsMessage.objects.bulk_create([SmsMessage(organization=scope.organization, campaign=campaign,
                branch_id=recipient['branch_id'], event_key=f'manual:{request_id}:{recipient["recipient"]}', trigger='manual',
                recipient=recipient['recipient'], recipient_name=recipient['recipient_name'], message=recipient['message'], scheduled_at=scheduled_at,
                requested_by=user, context={**recipient['context'], 'fingerprint': digest}) for recipient in recipients], batch_size=200)
    except IntegrityError:
        previous = SmsCampaign.objects.filter(organization=scope.organization, request_id=request_id).first()
        if previous and previous.request_fingerprint == digest and previous.created_by_id == user.pk: return campaign_result(previous), False
        raise
    return campaign_result(campaign), True
