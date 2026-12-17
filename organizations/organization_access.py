"""Explicit organization selection; sharing a group never makes records ownerless."""
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from .models import Organization, OrganizationAccess, GroupMembership


def available_organizations(user):
    if not user.is_authenticated or not user.is_active:
        return Organization.objects.none()
    if user.is_superuser:
        return Organization.objects.all().order_by('name', 'pk')
    access = Q(access_assignments__user=user) & (Q(access_assignments__branch__isnull=True) | Q(access_assignments__branch__status='Active'))
    access |= Q(group__memberships__user=user)
    if user.is_organization_user:
        access |= Q(owner=user)
    if user.branch_id and user.branch.status.lower() == 'active':
        access |= Q(pk=user.branch.organization_id)
    return Organization.objects.filter(access).distinct().order_by('name', 'pk')


def access_level(user, organization):
    if not user.is_active:
        raise PermissionDenied
    if user.is_superuser or (organization.owner_id == user.pk and user.is_organization_user):
        return 'admin', None
    membership = GroupMembership.objects.filter(group_id=organization.group_id, user=user).first() if organization.group_id else None
    assignment = OrganizationAccess.objects.filter(user=user, organization=organization).select_related('branch').first()
    if membership and membership.role == 'admin':
        return 'admin', None
    if assignment and (not assignment.branch_id or assignment.branch.status.lower() == 'active'):
        return assignment.role, assignment.branch_id
    if membership:
        return 'viewer', None
    if user.branch_id and user.branch.organization_id == organization.pk and user.branch.status.lower() == 'active':
        return 'legacy', user.branch_id
    raise PermissionDenied


def selected_organization(request):
    # Query parameter also supports ordinary download links. Explicit invalid selections fail closed.
    value = request.headers.get('X-Organization-ID') or request.GET.get('workspace_organization') or request.session.get('active_organization_id')
    return value
