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

@organization_access
def dashboard(request):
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
