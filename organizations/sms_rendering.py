"""Render SMS content with organization identity read from the backend."""
import re
from string import Formatter
from django.core.exceptions import ValidationError
from django.utils import timezone
from .models import Organization, Branch

PLACEHOLDERS = ['organization', 'organization_name', 'company_name', 'organization_label', 'branch', 'branch_name',
                'recipient_name', 'customer', 'customer_name', 'mobile', 'employee', 'employee_name', 'inquiry',
                'reference', 'reference_number', 'amount', 'date', 'title', 'project', 'phase', 'due_at']


def validate_template(template):
    if not isinstance(template, str) or not template.strip() or len(template) > 1000:
        raise ValidationError('Enter a message of 1-1000 characters.')
    try:
        for _, field, spec, conversion in Formatter().parse(template):
            if field is not None and (field not in PLACEHOLDERS or spec or conversion): raise ValueError
    except ValueError:
        raise ValidationError('Use only the listed {placeholder} names, without formatting or conversions.')


def saved_identity(organization_id, branch_id=None):
    organization_name = Organization.objects.values_list('name', flat=True).get(pk=organization_id)
    branch_name = ''
    if branch_id:
        branch_name = Branch.objects.filter(pk=branch_id, organization_id=organization_id).values_list('name', flat=True).first()
        if branch_name is None: raise ValidationError('Choose a branch belonging to this organization.')
    return organization_name, branch_name


def render_message(template, organization_name, branch_name='', values=None):
    validate_template(template)
    values = values or {}
    fields = {key: '' for key in PLACEHOLDERS}
    fields.update({key: str(value) if value is not None else '' for key, value in values.items() if key in PLACEHOLDERS})
    # Caller-supplied identity fields cannot override the saved backend identity.
    fields.update(organization=organization_name, organization_name=organization_name, company_name=organization_name,
                  branch=branch_name, branch_name=branch_name,
                  organization_label=organization_name + (f' - {branch_name}' if branch_name else ''))
    fields['recipient_name'] = fields['recipient_name'] or fields['customer'] or fields['employee']
    fields['customer_name'] = fields['customer_name'] or fields['customer']
    fields['employee_name'] = fields['employee_name'] or fields['employee']
    fields['reference_number'] = fields['reference_number'] or fields['reference']
    fields['date'] = fields['date'] or timezone.localdate().isoformat()
    text = template.format(**fields).strip()
    def included(name):
        return bool(name and re.search(r'(?<!\w)' + re.escape(name.casefold()) + r'(?!\w)', text.casefold()))
    missing = [name for name in [organization_name, branch_name] if name and not included(name)]
    if missing: text += '\n' + ' - '.join(dict.fromkeys(missing))
    if len(text) > 1000:
        raise ValidationError('The message including organization/branch details exceeds 1000 characters. Shorten the message.')
    return text
