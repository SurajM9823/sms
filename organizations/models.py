from django.contrib.auth.models import AbstractUser
from django.db import models


class Customer(models.Model):
    organization = models.ForeignKey('Organization', on_delete=models.CASCADE, related_name='customers')
    branch = models.ForeignKey('Branch', on_delete=models.PROTECT, related_name='customers')
    name = models.CharField(max_length=200)
    mobile = models.CharField(max_length=10)
    customer_type = models.CharField(max_length=20, choices=[(v, v) for v in ['Homeowner', 'Contractor', 'Architect', 'Business']], default='Homeowner')
    company = models.CharField(max_length=200, blank=True)
    email = models.EmailField(blank=True)
    address = models.CharField(max_length=500, blank=True)
    delivery_address = models.CharField(max_length=500, blank=True)
    notes = models.TextField(max_length=2000, blank=True)
    status = models.CharField(max_length=8, choices=[('Active', 'Active'), ('Inactive', 'Inactive')], default='Active')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'pk']
        constraints = [models.UniqueConstraint(fields=['organization', 'mobile'], name='unique_customer_mobile_per_org')]

    def clean(self):
        from django.core.exceptions import ValidationError
        from .customer_api import normalize_mobile
        self.mobile = normalize_mobile(self.mobile)
        if self.branch_id and self.organization_id and self.branch.organization_id != self.organization_id:
            raise ValidationError({'branch': 'Choose a branch in your organization.'})

    def __str__(self):
        return f'{self.name} ({self.mobile})'

class User(AbstractUser):
    branch = models.ForeignKey('Branch', null=True, blank=True, on_delete=models.PROTECT, related_name='users')
    role = models.ForeignKey('Role', null=True, blank=True, on_delete=models.PROTECT, related_name='users')
    is_organization_user = models.BooleanField(default=True, verbose_name='Organization user')

class Organization(models.Model):
    owner = models.OneToOneField(User, on_delete=models.PROTECT, related_name='organization')
    name = models.CharField(max_length=200)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    address = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    def __str__(self):
        return self.name

class Branch(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='branches')
    name = models.CharField(max_length=200)
    code = models.SlugField(max_length=30)
    status = models.CharField(max_length=8, choices=[('Active', 'Active'), ('Inactive', 'Inactive')], default='Active')
    manager_name = models.CharField(max_length=150, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    address = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['organization', 'code'], name='unique_branch_code_per_org')]
    def __str__(self):
        return f'{self.name} ({self.organization})'


class Role(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='roles')
    name = models.CharField(max_length=100)
    can_manage_users = models.BooleanField(default=False)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(models.functions.Lower('name'), 'organization', name='unique_role_name_per_org')]

    def __str__(self):
        return self.name


class Designation(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='designations')
    name = models.CharField(max_length=100)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(models.functions.Lower('name'), 'organization', name='unique_designation_name_per_org')]

    def __str__(self):
        return self.name


class Employee(models.Model):
    employee_code = models.CharField(max_length=30, blank=True)
    department = models.CharField(max_length=100, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    daily_report_required = models.BooleanField(default=True)
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='employee')
    designation = models.ForeignKey(Designation, on_delete=models.PROTECT)
    phone = models.CharField(max_length=30, blank=True)
    joined_on = models.DateField(null=True, blank=True)
    address = models.TextField(blank=True)

    def clean(self):
        from django.core.exceptions import ValidationError
        if not self.user_id or not self.designation_id:
            return
        if not self.user.branch_id or self.designation.organization_id != self.user.branch.organization_id:
            raise ValidationError("Employee designation must belong to the user's branch organization.")

    def __str__(self):
        return self.user.get_full_name() or self.user.username


class DailyReport(models.Model):
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT, related_name='daily_reports')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='daily_reports')
    date = models.DateField()
    work_completed = models.TextField()
    work_pending = models.TextField(blank=True)
    remarks = models.TextField(blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date', '-pk']
        constraints = [models.UniqueConstraint(fields=['employee', 'branch', 'date'], name='unique_employee_daily_report')]


class FieldReport(models.Model):
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT, related_name='field_reports')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='field_reports')
    date = models.DateField()
    customer_or_org = models.CharField(max_length=200)
    location = models.CharField(max_length=200)
    purpose = models.CharField(max_length=200)
    work_details = models.TextField()
    outcome = models.TextField(blank=True)
    next_follow_up = models.DateField(null=True, blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date', '-pk']


class SmsGateway(models.Model):
    organization = models.OneToOneField(Organization, on_delete=models.CASCADE, related_name='sms_gateway')
    sender_id = models.CharField(max_length=30, blank=True)
    encrypted_token = models.TextField(blank=True, editable=False)
    enabled = models.BooleanField(default=False)
    updated_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)


class SmsTestAttempt(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='sms_test_attempts')
    requested_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')
    request_id = models.UUIDField()
    recipient = models.CharField(max_length=10)
    message = models.TextField()
    sender_id = models.CharField(max_length=30)
    status = models.CharField(max_length=12, choices=[('Sending', 'Sending'), ('Queued', 'Queued'), ('Failed', 'Failed'), ('Unknown', 'Unknown')], default='Sending')
    detail = models.CharField(max_length=250, blank=True)
    sms_count = models.PositiveIntegerField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['organization', 'request_id'], name='unique_org_sms_test_request')]
