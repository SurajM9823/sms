"""Explicit organization selection; sharing a group never makes records ownerless."""
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from .models import Organization, OrganizationMembership, OrganizationAccess


def available_organizations(user):
    if not user.is_authenticated or not user.is_active:
        return Organization.objects.none()
    if user.is_superuser:
        return Organization.objects.all().order_by('name', 'pk')
    # Membership records the relationship; viewing an organization requires an
    # explicit view grant. Owners retain access independently of grants.
    access = Q(owner=user) | Q(
        access_assignments__user=user,
        access_assignments__permission='view_organization',
    )
    return Organization.objects.filter(access).distinct().order_by('name', 'pk')


def access_level(user, organization):
    if not user.is_active:
        raise PermissionDenied
    if user.is_superuser or organization.owner_id == user.pk:
        return 'admin', None
    view_grants = OrganizationAccess.objects.filter(
        user=user,
        organization=organization,
        permission='view_organization',
    )
    if view_grants.filter(branch__isnull=True).exists():
        return 'delegated', None
    branch_ids = list(view_grants.filter(branch__isnull=False).values_list('branch_id', flat=True))
    if branch_ids:
        return 'delegated', branch_ids
    if OrganizationMembership.objects.filter(user=user, organization=organization).exists():
        return 'member', []
    raise PermissionDenied


def selected_organization(request):
    # Query parameter also supports ordinary download links. Explicit invalid selections fail closed.
    value = request.headers.get('X-Organization-ID') or request.GET.get('workspace_organization') or request.session.get('active_organization_id')
    return value
