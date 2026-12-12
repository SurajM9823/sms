"""Read-only CRM overview from persistent records, with explicit date bases."""
from decimal import Decimal, ROUND_HALF_UP
from django import forms
from django.db import transaction
from django.db.models import Count, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import Branch, Customer, Inquiry, FollowUp, Sale, CustomerActivity, Project
from .workspace_api import endpoint, valid, integer


class PeriodForm(forms.Form):
    start = forms.DateField()
    end = forms.DateField()

    def clean(self):
        values = super().clean()
        if values.get('start') and values.get('end') and values['start'] > values['end']:
            raise forms.ValidationError('Start date must be on or before end date.')
        return values


@endpoint(['GET'])
@transaction.atomic
def overview(request):
    scope = request.scope
    today = timezone.localdate()
    form = valid(PeriodForm({'start': request.GET.get('from', today.replace(day=1).isoformat()),
                             'end': request.GET.get('to', today.isoformat())}))
    start, end = form.cleaned_data['start'], form.cleaned_data['end']
    branch = request.GET.get('branch', 'all')
    selected = None
    if branch != 'all':
        selected = get_object_or_404(Branch, pk=integer(branch, 'branch'), organization=scope.organization)
    customers = Customer.objects.filter(organization=scope.organization)
    inquiries = Inquiry.objects.filter(customer__organization=scope.organization)
    sales = Sale.objects.filter(organization=scope.organization, is_voided=False)
    follow_ups = FollowUp.objects.filter(inquiry__customer__organization=scope.organization)
    activities = CustomerActivity.objects.filter(customer__organization=scope.organization)
    projects = Project.objects.filter(organization=scope.organization)
    if selected:
        customers = customers.filter(branch=selected)
        inquiries = inquiries.filter(branch=selected)
        sales = sales.filter(branch=selected)
        follow_ups = follow_ups.filter(inquiry__branch=selected)
        activities = activities.filter(branch=selected)
        projects = projects.filter(branch=selected)
    cohort = inquiries.filter(created_at__date__range=(start, end))
    stage_counts = dict(cohort.order_by().values('status').annotate(count=Count('pk')).values_list('status', 'count'))
    won, lost = stage_counts.get('Won', 0), stage_counts.get('Lost', 0)
    finalized = won + lost
    rate = str((Decimal(won) * 100 / finalized).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)) if finalized else None
    selected_sales = sales.filter(date__range=(start, end))
    sale_stats = selected_sales.aggregate(count=Count('pk'), total=Sum('amount'))
    project_stats = projects.filter(created_at__date__range=(start, end)).aggregate(count=Count('pk'), estimated=Sum('estimated_value'))
    pending = follow_ups.filter(status='Pending')
    now = timezone.now()
    overdue = pending.filter(due_at__lt=now)

    def follow_up_data(row):
        return {'id': row.pk, 'inquiry_id': row.inquiry_id, 'customer_id': row.inquiry.customer_id,
                'customer_name': row.inquiry.customer.name, 'branch_name': row.inquiry.branch.name,
                'action': row.action, 'due_at': row.due_at.isoformat(), 'priority': row.priority,
                'employee': row.assigned_employee.user.get_full_name() or row.assigned_employee.user.username if row.assigned_employee else 'Unassigned'}

    related = ('inquiry__customer', 'inquiry__branch', 'assigned_employee__user')
    return JsonResponse({
        'period': {'from': start.isoformat(), 'to': end.isoformat()},
        'branch': {'id': selected.pk, 'name': selected.name} if selected else None,
        'generated_at': now.isoformat(),
        'customers_registered': customers.filter(created_at__date__range=(start, end)).count(),
        'inquiries_registered': cohort.count(),
        'stages': [{'stage': value, 'count': stage_counts.get(value, 0)} for value, _ in Inquiry.STAGES],
        'conversion': {'won': won, 'lost': lost, 'eligible': finalized, 'rate': rate},
        'sales': {'count': sale_stats['count'], 'total': format(sale_stats['total'] or Decimal('0'), '.2f')},
        'projects': {'registered': project_stats['count'], 'estimated_value': format(project_stats['estimated'] or Decimal('0'), '.2f'), 'by_status': list(projects.order_by().values('status').annotate(count=Count('pk')))},
        'follow_ups': {'pending': pending.count(), 'overdue': overdue.count(),
                      'upcoming': [follow_up_data(row) for row in pending.filter(due_at__gte=now).select_related(*related).order_by('due_at', 'pk')[:5]],
                      'oldest_overdue': [follow_up_data(row) for row in overdue.select_related(*related).order_by('due_at', 'pk')[:5]]},
        'recent_sales': [{'id': row.pk, 'customer_id': row.customer_id, 'customer_name': row.customer.name,
                          'inquiry_id': row.inquiry_id, 'reference': row.reference, 'amount': str(row.amount),
                          'date': row.date.isoformat(), 'branch_name': row.branch.name}
                         for row in selected_sales.select_related('customer', 'branch').order_by('-date', '-pk')[:5]],
        'recent_activities': [{'id': row.pk, 'customer_id': row.customer_id, 'customer_name': row.customer.name,
                               'type': row.activity_type, 'occurred_at': row.occurred_at.isoformat(), 'branch_name': row.branch.name}
                              for row in activities.filter(occurred_at__date__range=(start, end)).select_related('customer', 'branch').order_by('-occurred_at', '-pk')[:5]],
    })
