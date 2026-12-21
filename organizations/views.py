from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.shortcuts import redirect, render

from .forms import OrganizationForm, BranchForm
from .models import Organization, OrganizationAccess


def organization_access(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        from .organization_access import selected_organization
        from .workspace_api import Scope
        try:
            scope = Scope(request.user, selected_organization(request))
        except PermissionDenied:
            scope = None
        if scope and scope.has_permission('manage_organization', organization=True):
            request.organization_scope = scope
        elif not (request.user.is_organization_user and not request.user.owned_organizations.exists()):
            raise PermissionDenied('Organization access is required.')
        else:
            request.organization_scope = None
        return view(request, *args, **kwargs)
    return wrapped


def branch_access(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        from .organization_access import selected_organization
        from .workspace_api import Scope
        scope = Scope(request.user, selected_organization(request))
        if not scope.has_permission('manage_branches', organization=True):
            raise PermissionDenied('Branch management access is required.')
        request.organization_scope = scope
        return view(request, *args, **kwargs)
    return wrapped

@login_required
def dashboard(request):
    from .organization_access import available_organizations, selected_organization
    if not available_organizations(request.user).exists():
        if request.user.is_organization_user and not request.user.owned_organizations.exists():
            return redirect('organization_edit')
        raise PermissionDenied('Organization access is required.')
    owned = request.user.owned_organizations.exists()
    if request.user.branch_id and not owned and not request.user.is_superuser:
        return redirect('branch_detail', pk=request.user.branch_id)
    from .workspace_api import Scope
    scope = Scope(request.user, selected_organization(request))
    if not scope.has_permission('view_organization'):
        raise PermissionDenied('Organization access is required.')
    organization = scope.organization
    return render(request, 'organizations/dashboard.html', {'organization': organization})

@organization_access
def organization_edit(request):
    scope = getattr(request, 'organization_scope', None)
    organization = scope.organization if scope else Organization.objects.filter(owner=request.user).first()
    is_new = organization is None
    form = OrganizationForm(request.POST if request.method == 'POST' else None, instance=organization)
    if request.method == 'POST' and form.is_valid():
        organization = form.save(commit=False)
        if is_new:
            organization.owner = request.user
        organization.save()
        messages.success(request, 'Organization saved successfully.')
        return redirect('dashboard')
    return render(request, 'organizations/form.html', {'form': form, 'title': 'Organization details'})

@branch_access
def branch_create(request):
    scope = getattr(request, 'organization_scope', None)
    organization = scope.organization if scope else Organization.objects.filter(owner=request.user).first()
    if organization is None:
        messages.info(request, 'Create your organization before adding branches.')
        return redirect('organization_edit')
    form = BranchForm(request.POST if request.method == 'POST' else None, organization=organization)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Branch created successfully.')
        return redirect('dashboard')
    return render(request, 'organizations/form.html', {'form': form, 'title': 'Create a branch'})


from django.shortcuts import get_object_or_404
from django.http import JsonResponse
from django.views.decorators.http import require_POST
from django.db import IntegrityError, transaction
from .models import Branch, Role, Designation
from .forms import BranchUserForm


def accessible_branch(request, pk):
    branch = get_object_or_404(Branch, pk=pk)
    owner = branch.organization.owner_id == request.user.pk or request.user.is_superuser
    access = OrganizationAccess.objects.filter(user=request.user, organization=branch.organization)
    manager = owner or access.filter(permission__in=['manage_employees', 'manage_branches']).filter(Q(branch__isnull=True) | Q(branch=branch)).exists()
    if not (owner or manager):
        raise PermissionDenied('Branch management access is required.')
    return branch


@login_required
def branch_detail(request, pk):
    branch = get_object_or_404(Branch, pk=pk)
    branch_access = OrganizationAccess.objects.filter(user=request.user, organization=branch.organization, permission='view_organization').filter(Q(branch__isnull=True) | Q(branch=branch)).exists()
    if branch.organization.owner_id != request.user.pk and not request.user.is_superuser and not branch_access:
        raise PermissionDenied('Branch access is required.')
    can_manage = bool(request.user.is_superuser or branch.organization.owner_id == request.user.pk or OrganizationAccess.objects.filter(user=request.user, organization=branch.organization, permission__in=['manage_employees', 'manage_branches']).filter(Q(branch__isnull=True) | Q(branch=branch)).exists())
    members = branch.users.select_related('role', 'employee__designation')
    if not can_manage:
        members = members.filter(pk=request.user.pk)
    return render(request, 'organizations/branch.html', {'branch': branch, 'members': members, 'can_manage': can_manage})


@login_required
def branch_user_create(request, pk):
    branch = accessible_branch(request, pk)
    for name, manage in [('Branch Admin', True), ('Employee', False), ('User', False)]:
        if not Role.objects.filter(organization=branch.organization, name__iexact=name).exists():
            Role.objects.get_or_create(organization=branch.organization, name=name, defaults={'can_manage_users': manage})
    form = BranchUserForm(request.POST if request.method == 'POST' else None, branch=branch)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'User and selected employee profile created.')
        return redirect('branch_detail', pk=branch.pk)
    return render(request, 'organizations/user_form.html', {'branch': branch, 'form': form})


@login_required
@require_POST
def lookup_create(request, pk, kind):
    branch = accessible_branch(request, pk)
    model = {'roles': Role, 'designations': Designation}.get(kind)
    if model is None:
        return JsonResponse({'error': 'Unknown list.'}, status=404)
    name = request.POST.get('name', '').strip()
    if not name or len(name) > 100:
        return JsonResponse({'error': 'Enter a name of 1-100 characters.'}, status=400)
    manager = request.POST.get('can_manage_users') == 'true'
    if model is Role and manager and branch.organization.owner_id != request.user.pk:
        raise PermissionDenied('Only the organization owner can create administrator roles.')
    obj = model.objects.filter(organization=branch.organization, name__iexact=name).first()
    if obj is None:
        try:
            with transaction.atomic():
                extra = {'can_manage_users': manager} if model is Role else {}
                obj = model.objects.create(organization=branch.organization, name=name, **extra)
        except IntegrityError:
            obj = model.objects.get(organization=branch.organization, name__iexact=name)
    return JsonResponse({'id': obj.pk, 'name': obj.name})
