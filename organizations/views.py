from functools import wraps
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from .forms import OrganizationForm, BranchForm
from .models import Organization

def organization_access(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_organization_user:
            raise PermissionDenied('Organization access is required.')
        return view(request, *args, **kwargs)
    return wrapped

@login_required
def dashboard(request):
    if not request.user.is_organization_user and not request.user.branch_id:
        raise PermissionDenied('Organization access is required.')
    if request.user.branch_id:
        return redirect('branch_detail', pk=request.user.branch_id)
    organization = Organization.objects.filter(owner=request.user).first()
    return render(request, 'organizations/dashboard.html', {'organization': organization})

@organization_access
def organization_edit(request):
    organization = Organization.objects.filter(owner=request.user).first()
    form = OrganizationForm(request.POST if request.method == 'POST' else None, instance=organization)
    if request.method == 'POST' and form.is_valid():
        organization = form.save(commit=False)
        organization.owner = request.user
        organization.save()
        messages.success(request, 'Organization saved successfully.')
        return redirect('dashboard')
    return render(request, 'organizations/form.html', {'form': form, 'title': 'Organization details'})

@organization_access
def branch_create(request):
    organization = Organization.objects.filter(owner=request.user).first()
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
    owner = branch.organization.owner_id == request.user.pk and request.user.is_organization_user
    manager = (request.user.branch_id == branch.pk and request.user.role_id
               and request.user.role.organization_id == branch.organization_id
               and request.user.role.can_manage_users)
    if not (owner or manager):
        raise PermissionDenied('Branch management access is required.')
    return branch


@login_required
def branch_detail(request, pk):
    branch = get_object_or_404(Branch, pk=pk)
    if request.user.branch_id != branch.pk and branch.organization.owner_id != request.user.pk:
        raise PermissionDenied('Branch access is required.')
    can_manage = bool((branch.organization.owner_id == request.user.pk and request.user.is_organization_user) or (request.user.branch_id == branch.pk and request.user.role_id and request.user.role.organization_id == branch.organization_id and request.user.role.can_manage_users))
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
