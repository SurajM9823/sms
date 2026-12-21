from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from .models import (
    Branch,
    BranchMembership,
    DailyReport,
    Designation,
    Employee,
    FieldReport,
    GroupMembership,
    Organization,
    OrganizationAccess,
    OrganizationGroup,
    OrganizationMembership,
    Role,
    User,
)

admin.site.site_header = "SMS Administration"
admin.site.site_title = "SMS Admin"
admin.site.index_title = "Organization management"


@admin.register(User)
class OrganizationUserAdmin(UserAdmin):
    fieldsets = UserAdmin.fieldsets + (("SMS access", {"fields": ("is_organization_user",)}),)
    add_fieldsets = UserAdmin.add_fieldsets + (("SMS access", {"fields": ("email", "is_organization_user")}),)
    list_display = ("username", "email", "is_organization_user", "is_active", "is_staff")

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    has_add_permission = has_view_permission
    has_change_permission = has_view_permission
    has_delete_permission = has_view_permission


@admin.register(Organization)
class OrganizationAdmin(admin.ModelAdmin):
    list_display = ("name", "group", "owner", "email", "created_at")
    list_filter = ("group",)
    search_fields = ("name", "owner__username")
    autocomplete_fields = ("owner",)


@admin.register(Branch)
class BranchAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "organization", "phone")
    list_filter = ("organization",)
    search_fields = ("name", "code")


admin.site.register(Role)
admin.site.register(Designation)
admin.site.register(Employee)

admin.site.register(DailyReport)
admin.site.register(FieldReport)
admin.site.register(OrganizationGroup)


@admin.register(GroupMembership)
class GroupMembershipAdmin(admin.ModelAdmin):
    list_display = ("group", "user")
    list_filter = ("group",)
    search_fields = ("group__name",)


@admin.register(OrganizationMembership)
class OrganizationMembershipAdmin(admin.ModelAdmin):
    list_display = ("user", "organization")
    list_filter = ("organization",)
    search_fields = ("organization__name",)


@admin.register(BranchMembership)
class BranchMembershipAdmin(admin.ModelAdmin):
    list_display = ("user", "branch")
    list_filter = ("branch",)
    search_fields = ("branch__name",)


@admin.register(OrganizationAccess)
class OrganizationAccessAdmin(admin.ModelAdmin):
    list_display = ("user", "organization", "branch", "permission")
    list_filter = ("organization", "branch", "permission")
    search_fields = ("organization__name", "branch__name")
