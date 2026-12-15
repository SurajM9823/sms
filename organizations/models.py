from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone


class CustomerType(models.Model):
    organization = models.ForeignKey('Organization', on_delete=models.CASCADE, related_name='customer_types')
    name = models.CharField(max_length=80)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(models.functions.Lower('name'), 'organization', name='unique_customer_type_name_per_org')]

    def __str__(self):
        return self.name


class ProductCategory(models.Model):
    organization = models.ForeignKey('Organization', on_delete=models.CASCADE, related_name='product_categories')
    name = models.CharField(max_length=200)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name', 'pk']
        constraints = [models.UniqueConstraint(models.functions.Lower('name'), 'organization', name='unique_product_category_per_org')]

    def __str__(self):
        return self.name


class Customer(models.Model):
    organization = models.ForeignKey('Organization', on_delete=models.CASCADE, related_name='customers')
    branch = models.ForeignKey('Branch', on_delete=models.PROTECT, related_name='customers')
    name = models.CharField(max_length=200)
    mobile = models.CharField(max_length=10)
    customer_type = models.CharField(max_length=80, default='Homeowner')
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

class Inquiry(models.Model):
    SOURCES = [(value, value) for value in ['Showroom visit', 'Phone inquiry', 'Website / Social media', 'Employee reference', 'Employee site visit', 'Other']]
    STAGES = [(value, value) for value in ['New Inquiry', 'Contacted', 'Requirement Collected', 'Site Visit / Measurement', 'Quotation / Proposal', 'Follow-up / Negotiation', 'On Hold', 'Lost', 'Won']]
    LOSS_REASONS = [(value, value) for value in ['Price too high', 'Competitor selected', 'Project cancelled', 'Product unavailable', 'Customer stopped responding', 'Poor follow-up', 'Other']]
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name='inquiries')
    branch = models.ForeignKey('Branch', on_delete=models.PROTECT, related_name='inquiries')
    registered_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='registered_inquiries')
    assigned_employee = models.ForeignKey('Employee', null=True, blank=True, on_delete=models.PROTECT, related_name='inquiries')
    assigned_employees = models.ManyToManyField('Employee', blank=True, related_name='assigned_inquiries')
    categories = models.ManyToManyField(ProductCategory, blank=True, related_name='inquiries')
    source = models.CharField(max_length=30, choices=SOURCES)
    interested_in = models.CharField(max_length=200, blank=True)
    requirements = models.TextField(max_length=4000)
    estimated_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    next_follow_up = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=30, choices=STAGES, default='New Inquiry', editable=False)
    version = models.PositiveIntegerField(default=0)
    loss_reason = models.CharField(max_length=40, choices=LOSS_REASONS, blank=True)
    request_id = models.UUIDField()
    request_fingerprint = models.CharField(max_length=64, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def initial_activity(self):
        return self.activity_entries.get(is_initial=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['branch', 'request_id'], name='unique_branch_inquiry_request')]


class CustomerActivity(models.Model):
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name='activities')
    inquiry = models.ForeignKey(Inquiry, null=True, blank=True, on_delete=models.PROTECT, related_name='activity_entries')
    is_initial = models.BooleanField(default=True)
    branch = models.ForeignKey('Branch', on_delete=models.PROTECT, related_name='customer_activities')
    recorded_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='customer_activities')
    activity_type = models.CharField(max_length=30)
    notes = models.TextField(max_length=4000)
    occurred_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    request_id = models.UUIDField(null=True, blank=True)
    request_fingerprint = models.CharField(max_length=64, blank=True, editable=False)

    class Meta:
        ordering = ['-occurred_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['inquiry'], condition=models.Q(is_initial=True), name='unique_initial_inquiry_activity'),
                       models.UniqueConstraint(fields=['customer', 'request_id'], name='unique_customer_activity_request')]


class InquiryStageChange(models.Model):
    inquiry = models.ForeignKey(Inquiry, on_delete=models.PROTECT, related_name='stage_changes')
    from_stage = models.CharField(max_length=30)
    to_stage = models.CharField(max_length=30)
    reason = models.TextField(max_length=2000)
    loss_reason = models.CharField(max_length=40, blank=True)
    changed_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='inquiry_stage_changes')
    changed_at = models.DateTimeField(auto_now_add=True)
    request_id = models.UUIDField()
    request_fingerprint = models.CharField(max_length=64, editable=False)

    class Meta:
        ordering = ['changed_at', 'pk']
        constraints = [models.UniqueConstraint(fields=['inquiry', 'request_id'], name='unique_inquiry_stage_change_request')]


class Sale(models.Model):
    organization = models.ForeignKey('Organization', on_delete=models.PROTECT, related_name='sales')
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name='sales')
    inquiry = models.ForeignKey(Inquiry, null=True, blank=True, on_delete=models.PROTECT, related_name='sales')
    project = models.ForeignKey('Project', null=True, blank=True, on_delete=models.PROTECT, related_name='sales')
    branch = models.ForeignKey('Branch', on_delete=models.PROTECT, related_name='sales')
    employee = models.ForeignKey('Employee', null=True, blank=True, on_delete=models.PROTECT, related_name='sales')
    employees = models.ManyToManyField('Employee', blank=True, related_name='assigned_sales')
    categories = models.ManyToManyField(ProductCategory, blank=True, related_name='sales')
    date = models.DateField()
    reference = models.CharField(max_length=100)
    is_inventory = models.BooleanField(default=False)
    version = models.PositiveIntegerField(default=0)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    item_discount_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    discount_type = models.CharField(max_length=7, default='none')
    discount_value = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    bill_discount_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    notes = models.TextField(max_length=2000, blank=True)
    recorded_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='recorded_sales')
    created_at = models.DateTimeField(auto_now_add=True)
    request_id = models.UUIDField()
    request_fingerprint = models.CharField(max_length=64, editable=False)
    is_voided = models.BooleanField(default=False)
    voided_by = models.ForeignKey('User', null=True, blank=True, on_delete=models.SET_NULL, related_name='voided_sales')
    voided_at = models.DateTimeField(null=True, blank=True)
    void_reason = models.CharField(max_length=1000, blank=True)

    class Meta:
        ordering = ['-date', '-pk']
        constraints = [
            models.UniqueConstraint(fields=['organization', 'request_id'], name='unique_org_sale_request'),
            models.UniqueConstraint(models.functions.Lower('reference'), 'branch', name='unique_branch_sale_reference'),
            models.CheckConstraint(condition=models.Q(amount__gte=0)&(models.Q(is_inventory=True)|models.Q(amount__gt=0)), name='positive_sale_amount'),
        ]


class SaleItem(models.Model):
    sale = models.ForeignKey(Sale, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('InventoryProduct', null=True, blank=True, on_delete=models.PROTECT, related_name='sale_items')
    sku = models.CharField(max_length=80, blank=True)
    unit_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    gross_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    discount_type = models.CharField(max_length=7, default='none')
    discount_value = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    discount_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    bill_discount_share = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    line_total = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    category = models.ForeignKey(ProductCategory, null=True, blank=True, on_delete=models.SET_NULL, related_name='sale_items')
    name = models.CharField(max_length=200)
    quantity = models.DecimalField(max_digits=14, decimal_places=3)
    unit = models.CharField(max_length=30, blank=True)

    class Meta:
        ordering = ['pk']
        constraints = [
            models.CheckConstraint(condition=models.Q(quantity__gt=0), name='positive_sale_item_quantity'),
        ]


class SaleChange(models.Model):
    ACTIONS = [('corrected', 'Corrected'), ('voided', 'Voided')]

    sale = models.ForeignKey(Sale, on_delete=models.PROTECT, related_name='changes')
    action = models.CharField(max_length=20, choices=ACTIONS)
    reason = models.CharField(max_length=1000)
    before_data = models.JSONField(default=dict)
    after_data = models.JSONField(default=dict)
    actor = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='sale_changes')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']


class ProjectType(models.Model):
    organization = models.ForeignKey('Organization', on_delete=models.CASCADE, related_name='project_types')
    name = models.CharField(max_length=100)
    active = models.BooleanField(default=True)
    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(models.functions.Lower('name'), 'organization', name='unique_project_type_name_per_org')]


class ProjectStage(models.Model):
    organization = models.ForeignKey('Organization', on_delete=models.CASCADE, related_name='project_stages')
    name = models.CharField(max_length=100)
    position = models.PositiveIntegerField(default=0)
    active = models.BooleanField(default=True)
    class Meta:
        ordering = ['position', 'name']
        constraints = [models.UniqueConstraint(models.functions.Lower('name'), 'organization', name='unique_project_stage_name_per_org')]


class Project(models.Model):
    STATUS = [(v, v) for v in ['Planned', 'Active', 'On Hold', 'Completed', 'Cancelled']]
    organization = models.ForeignKey('Organization', on_delete=models.PROTECT, related_name='projects')
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name='projects')
    inquiry = models.ForeignKey(Inquiry, null=True, blank=True, on_delete=models.PROTECT, related_name='projects')
    branch = models.ForeignKey('Branch', on_delete=models.PROTECT, related_name='projects')
    name = models.CharField(max_length=200)
    project_type = models.ForeignKey(ProjectType, null=True, blank=True, on_delete=models.PROTECT, related_name='projects')
    stage = models.ForeignKey(ProjectStage, null=True, blank=True, on_delete=models.PROTECT, related_name='projects')
    site_address = models.CharField(max_length=500, blank=True)
    expected_quantity = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    quantity_unit = models.CharField(max_length=40, blank=True)
    interested_materials = models.JSONField(default=list, blank=True, null=False)
    estimated_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, default='NPR')
    expected_completion = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=STATUS, default='Planned')
    notes = models.TextField(max_length=4000, blank=True)
    assigned_employee = models.ForeignKey('Employee', null=True, blank=True, on_delete=models.PROTECT, related_name='projects')
    created_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='created_projects')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        ordering = ['-updated_at', '-pk']


class ProjectContact(models.Model):
    ROLE_CHOICES = [(v, v) for v in ['Company', 'Consultant', 'Contractor', 'Owner', 'Other']]
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name='contacts')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    name = models.CharField(max_length=200)
    organization_name = models.CharField(max_length=200, blank=True)
    mobile = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    address = models.CharField(max_length=500, blank=True)
    notes = models.TextField(max_length=1000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ['role', 'name']


class ProjectStageChange(models.Model):
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name='stage_changes')
    from_stage = models.CharField(max_length=100, blank=True)
    to_stage = models.CharField(max_length=100)
    reason = models.TextField(max_length=2000, blank=True)
    changed_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='project_stage_changes')
    changed_at = models.DateTimeField(auto_now_add=True)


class ProjectActivity(models.Model):
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name='activities')
    activity_type = models.CharField(max_length=40)
    notes = models.TextField(max_length=4000)
    occurred_at = models.DateTimeField()
    recorded_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='project_activities')
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ['-occurred_at', '-pk']


def project_attachment_path(instance, filename):
    import uuid
    from pathlib import Path
    return f'projects/{instance.project_id}/{uuid.uuid4().hex}{Path(filename).suffix.lower()}'


class ProjectAttachment(models.Model):
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name='attachments')
    file = models.FileField(upload_to=project_attachment_path)
    original_name = models.CharField(max_length=200)
    caption = models.CharField(max_length=500, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    uploaded_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['project', 'sha256'], condition=models.Q(sha256__gt=''), name='unique_project_attachment_content')]


def office_document_path(instance, filename):
    import uuid
    from pathlib import Path
    return f'documents/{instance.organization_id}/{uuid.uuid4().hex}{Path(filename).suffix.lower()}'


class DocumentFolder(models.Model):
    organization = models.ForeignKey('Organization', on_delete=models.PROTECT, related_name='document_folders')
    branch = models.ForeignKey('Branch', on_delete=models.PROTECT, related_name='document_folders')
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='children')
    customer = models.ForeignKey('Customer', null=True, blank=True, on_delete=models.PROTECT, related_name='document_folders')
    project = models.ForeignKey('Project', null=True, blank=True, on_delete=models.PROTECT, related_name='document_folders')
    name = models.CharField(max_length=120)
    created_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='created_document_folders')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['organization', 'branch', 'parent', 'name'], name='unique_document_folder_name'),
        ]


class OfficeDocument(models.Model):
    CATEGORIES = [(value, value) for value in ['Quotation', 'Drawing', 'Measurement', 'Handover', 'Other']]

    organization = models.ForeignKey('Organization', on_delete=models.PROTECT, related_name='office_documents')
    branch = models.ForeignKey('Branch', on_delete=models.PROTECT, related_name='office_documents')
    folder = models.ForeignKey(DocumentFolder, null=True, blank=True, on_delete=models.PROTECT, related_name='documents')
    file = models.FileField(upload_to=office_document_path)
    original_name = models.CharField(max_length=255)
    category = models.CharField(max_length=20, choices=CATEGORIES, default='Other')
    content_type = models.CharField(max_length=120)
    size = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    uploaded_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='office_documents')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']


class FollowUp(models.Model):
    ACTIONS = [(v, v) for v in ['Call', 'Showroom meeting', 'Site visit', 'Send quotation', 'Measurement', 'Other']]
    OUTCOMES = [(v, v) for v in ['Customer interested', 'Wants more time', 'Needs site visit', 'Quotation required', 'Purchased', 'Not interested', 'Other']]
    inquiry = models.ForeignKey(Inquiry, on_delete=models.PROTECT, related_name='follow_ups')
    action = models.CharField(max_length=30, choices=ACTIONS)
    due_at = models.DateTimeField(db_index=True)
    calendar_end = models.DateTimeField(null=True, blank=True)
    priority = models.CharField(max_length=6, choices=[(v, v) for v in ['High', 'Medium', 'Low']], default='Medium')
    assigned_employee = models.ForeignKey('Employee', null=True, blank=True, on_delete=models.PROTECT, related_name='follow_ups')
    notes = models.TextField(max_length=2000, blank=True)
    created_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='created_follow_ups')
    created_at = models.DateTimeField(auto_now_add=True)
    request_id = models.UUIDField()
    request_fingerprint = models.CharField(max_length=64, editable=False)
    previous = models.OneToOneField('self', null=True, blank=True, on_delete=models.PROTECT, related_name='next_action')
    status = models.CharField(max_length=9, default='Pending', editable=False)
    outcome = models.CharField(max_length=30, choices=OUTCOMES, blank=True)
    outcome_notes = models.TextField(max_length=2000, blank=True)
    completed_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='completed_follow_ups')
    completed_at = models.DateTimeField(null=True, blank=True)
    completion_fingerprint = models.CharField(max_length=64, blank=True, editable=False)
    version = models.PositiveIntegerField(default=0)
    cancelled_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='cancelled_follow_ups')
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.TextField(max_length=2000, blank=True)

    class Meta:
        ordering = ['due_at', 'pk']
        constraints = [models.UniqueConstraint(fields=['inquiry', 'request_id'], name='unique_inquiry_follow_up_request')]


class FollowUpChange(models.Model):
    follow_up = models.ForeignKey(FollowUp, on_delete=models.PROTECT, related_name='changes')
    kind = models.CharField(max_length=11, choices=[('Rescheduled', 'Rescheduled'), ('Cancelled', 'Cancelled')])
    old_due_at = models.DateTimeField()
    new_due_at = models.DateTimeField()
    old_calendar_end = models.DateTimeField(null=True, blank=True)
    new_calendar_end = models.DateTimeField(null=True, blank=True)
    old_status = models.CharField(max_length=9)
    new_status = models.CharField(max_length=9)
    reason = models.TextField(max_length=2000)
    changed_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='follow_up_changes')
    changed_at = models.DateTimeField(auto_now_add=True)
    request_id = models.UUIDField()
    request_fingerprint = models.CharField(max_length=64, editable=False)

    class Meta:
        ordering = ['changed_at', 'pk']
        constraints = [models.UniqueConstraint(fields=['follow_up', 'request_id'], name='unique_follow_up_change_request')]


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
    work_completed = models.TextField(blank=True)
    work_pending = models.TextField(blank=True)
    remarks = models.TextField(blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True)
    source_mode = models.CharField(max_length=10, default='manual')
    revision = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-date', '-pk']
        constraints = [models.UniqueConstraint(fields=['employee', 'branch', 'date'], name='unique_employee_daily_report')]


class FieldReport(models.Model):
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT, related_name='field_reports')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='field_reports')
    date = models.DateField()
    customer_or_org = models.CharField(max_length=200, blank=True)
    location = models.CharField(max_length=200, blank=True)
    purpose = models.CharField(max_length=200, blank=True)
    work_details = models.TextField(blank=True)
    outcome = models.TextField(blank=True)
    next_follow_up = models.DateField(null=True, blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True)
    source_mode = models.CharField(max_length=10, default='manual')
    revision = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-date', '-pk']


class ReportEvidence(models.Model):
    employee = models.ForeignKey(Employee, on_delete=models.PROTECT)
    report_date = models.DateField()
    daily = models.ForeignKey(DailyReport, null=True, on_delete=models.CASCADE, related_name='evidence')
    field = models.ForeignKey(FieldReport, null=True, on_delete=models.CASCADE, related_name='evidence')
    work = models.ForeignKey('WorkItem', null=True, on_delete=models.PROTECT)
    activity = models.ForeignKey(CustomerActivity, null=True, on_delete=models.PROTECT)
    recorded_activity = models.ForeignKey(CustomerActivity, null=True, on_delete=models.PROTECT,related_name='+')
    snapshot = models.JSONField()
    captured_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['pk']
        constraints = [
            models.CheckConstraint(condition=(models.Q(daily__isnull=False,field__isnull=True)|models.Q(daily__isnull=True,field__isnull=False)),name='report_evidence_one_report'),
            models.CheckConstraint(condition=(models.Q(work__isnull=False,activity__isnull=True)|models.Q(work__isnull=True,activity__isnull=False)),name='report_evidence_one_source'),
            models.UniqueConstraint(fields=['daily','work'],name='unique_daily_work_evidence'),
            models.UniqueConstraint(fields=['daily','activity'],name='unique_daily_activity_evidence'),
            models.UniqueConstraint(fields=['field','work'],name='unique_field_work_evidence'),
            models.UniqueConstraint(fields=['field','activity'],name='unique_field_activity_evidence'),
            models.UniqueConstraint(fields=['employee','report_date','work'],condition=models.Q(field__isnull=False),name='unique_employee_field_work_day'),
            models.UniqueConstraint(fields=['employee','report_date','activity'],condition=models.Q(field__isnull=False),name='unique_employee_field_activity_day'),
            models.UniqueConstraint(fields=['employee','report_date','recorded_activity'],condition=models.Q(field__isnull=False),name='unique_employee_field_recording'),
        ]


class EmployeeReportRevision(models.Model):
    daily = models.ForeignKey(DailyReport, null=True, on_delete=models.CASCADE, related_name='history')
    field = models.ForeignKey(FieldReport, null=True, on_delete=models.CASCADE, related_name='history')
    data = models.JSONField()
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    reason = models.CharField(max_length=1000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['pk']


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


class WorkItem(models.Model):
    TYPES = [(v, v) for v in ['Site visit', 'Measurement', 'Meeting', 'Quotation', 'Project issue', 'Office task', 'General work', 'Calendar event', 'Other']]
    STATUSES = [(v, v) for v in ['Assigned', 'In Progress', 'Submitted', 'Approved', 'Returned', 'Cancelled']]
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT)
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT)
    customer = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.PROTECT)
    inquiry = models.ForeignKey(Inquiry, null=True, blank=True, on_delete=models.PROTECT)
    project = models.ForeignKey(Project, null=True, blank=True, on_delete=models.PROTECT, related_name='work_items')
    title = models.CharField(max_length=200)
    work_type = models.CharField(max_length=20, choices=TYPES)
    priority = models.CharField(max_length=6, choices=[(v, v) for v in ['High', 'Medium', 'Low']], default='Medium')
    assigned_employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name='work_items')
    assigned_employees = models.ManyToManyField(Employee, blank=True, related_name='participating_work')
    categories = models.ManyToManyField(ProductCategory, blank=True, related_name='work_items')
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    due_at = models.DateTimeField(db_index=True)
    calendar_end = models.DateTimeField(null=True, blank=True)
    location = models.CharField(max_length=500, blank=True)
    instructions = models.TextField(max_length=4000, blank=True)
    status = models.CharField(max_length=12, choices=STATUSES, default='Assigned')
    outcome = models.TextField(max_length=4000, blank=True)
    met_contacts = models.JSONField(default=list, blank=True)
    discussed = models.TextField(max_length=4000, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    next_action = models.CharField(max_length=500, blank=True)
    next_date = models.DateField(null=True, blank=True)
    occurred_at = models.DateTimeField(null=True, blank=True)
    activity = models.OneToOneField(CustomerActivity, null=True, blank=True, on_delete=models.PROTECT, related_name='work_item')
    version = models.PositiveIntegerField(default=0)
    request_id = models.UUIDField()
    request_fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['due_at', 'pk']
        constraints = [models.UniqueConstraint(fields=['organization', 'request_id'], name='unique_work_request')]


class WorkEvent(models.Model):
    work = models.ForeignKey(WorkItem, on_delete=models.PROTECT, related_name='events')
    action = models.CharField(max_length=20)
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    notes = models.TextField(max_length=4000)
    snapshot = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']


def work_attachment_path(instance, filename):
    import uuid
    from pathlib import Path
    return f'work/{instance.work_id}/{uuid.uuid4().hex}{Path(filename).suffix.lower()}'


class WorkAttachment(models.Model):
    work = models.ForeignKey(WorkItem, on_delete=models.PROTECT, related_name='attachments')
    file = models.FileField(upload_to=work_attachment_path)
    original_name = models.CharField(max_length=200)
    caption = models.CharField(max_length=500, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    uploaded_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['work', 'sha256'], condition=models.Q(sha256__gt=''), name='unique_work_attachment_content')]


class SmsRule(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    trigger = models.CharField(max_length=40)
    enabled = models.BooleanField(default=False)
    template = models.TextField(max_length=1000)
    delay_minutes = models.PositiveIntegerField(default=0)
    lead_minutes = models.PositiveIntegerField(default=60)
    send_hour = models.PositiveSmallIntegerField(default=9)
    updated_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['trigger']
        constraints = [models.UniqueConstraint(fields=['organization', 'trigger'], name='unique_sms_rule')]


class SmsPolicy(models.Model):
    organization = models.OneToOneField(Organization, on_delete=models.CASCADE)
    quiet_hours_enabled = models.BooleanField(default=True)
    quiet_start_hour = models.PositiveSmallIntegerField(default=20)
    quiet_end_hour = models.PositiveSmallIntegerField(default=8)
    queue_paused = models.BooleanField(default=False)
    updated_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    updated_at = models.DateTimeField(auto_now=True)


class SmsCampaign(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT)
    branch = models.ForeignKey(Branch, null=True, blank=True, on_delete=models.PROTECT)
    request_id = models.UUIDField()
    request_fingerprint = models.CharField(max_length=64)
    audience = models.CharField(max_length=30)
    message = models.TextField(max_length=1000)
    scheduled_at = models.DateTimeField()
    recipient_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(default=0)
    paused = models.BooleanField(default=False)
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['organization', 'request_id'], name='unique_sms_campaign_request')]


class SmsWorkerState(models.Model):
    name = models.CharField(max_length=30, primary_key=True, default='main')
    lease_owner = models.CharField(max_length=36, blank=True)
    lease_until = models.DateTimeField(null=True)
    heartbeat_at = models.DateTimeField(null=True)
    last_generated_at = models.DateTimeField(null=True)
    last_finished_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=300, blank=True)


class SmsMessage(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT)
    campaign = models.ForeignKey(SmsCampaign, null=True, blank=True, on_delete=models.PROTECT, related_name='messages')
    branch = models.ForeignKey(Branch, null=True, on_delete=models.PROTECT)
    rule = models.ForeignKey(SmsRule, null=True, on_delete=models.PROTECT)
    event_key = models.CharField(max_length=200)
    trigger = models.CharField(max_length=40)
    recipient = models.CharField(max_length=30)
    recipient_name = models.CharField(max_length=200, blank=True)
    message = models.TextField(max_length=1000)
    scheduled_at = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=12, default='Pending', db_index=True)
    detail = models.CharField(max_length=500, blank=True)
    context = models.JSONField(default=dict)
    sender_id = models.CharField(max_length=30, blank=True)
    sms_count = models.PositiveIntegerField(null=True)
    requested_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    claimed_at = models.DateTimeField(null=True)
    attempts = models.PositiveIntegerField(default=0)
    retryable = models.BooleanField(default=False)
    processed_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['organization', 'event_key'], name='unique_sms_event')]


class Notification(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    event_key = models.CharField(max_length=220)
    kind = models.CharField(max_length=40)
    title = models.CharField(max_length=200)
    body = models.TextField(max_length=2000)
    url = models.CharField(max_length=300)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-pk']
        constraints = [models.UniqueConstraint(fields=['recipient', 'event_key'], name='unique_user_notification_event')]
        indexes = [models.Index(fields=['recipient', 'read_at', '-id'], name='notification_inbox_idx')]


class PushSubscription(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='push_subscriptions')
    endpoint_hash = models.CharField(max_length=64, unique=True)
    subscription = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class NotificationDelivery(models.Model):
    notification = models.ForeignKey(Notification, on_delete=models.CASCADE)
    subscription = models.ForeignKey(PushSubscription, on_delete=models.CASCADE)
    status = models.CharField(max_length=12, default='Pending')
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    detail = models.CharField(max_length=200, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['notification', 'subscription'], name='unique_notification_push')]
        indexes = [models.Index(fields=['status', 'next_attempt_at'], name='notification_push_due_idx')]


class ChatConversation(models.Model):
    KIND_CHOICES = [('direct', 'Direct'), ('group', 'Group')]
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name='chat_conversations')
    kind = models.CharField(max_length=8, choices=KIND_CHOICES)
    title = models.CharField(max_length=120, blank=True)
    direct_key = models.CharField(max_length=80, blank=True)
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='created_chat_conversations')
    members = models.ManyToManyField(
        User,
        through='ChatMembership',
        through_fields=('conversation', 'user'),
        related_name='chat_conversations',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-updated_at', '-pk']
        constraints = [
            models.UniqueConstraint(fields=['organization', 'direct_key'], condition=models.Q(direct_key__gt=''), name='unique_direct_chat_pair'),
        ]


class ChatMembership(models.Model):
    conversation = models.ForeignKey(ChatConversation, on_delete=models.CASCADE, related_name='memberships')
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name='chat_memberships')
    added_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')
    last_read_at = models.DateTimeField(null=True, blank=True)
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['conversation', 'user'], name='unique_chat_member')]


class ChatMessage(models.Model):
    conversation = models.ForeignKey(ChatConversation, on_delete=models.PROTECT, related_name='messages')
    sender = models.ForeignKey(User, on_delete=models.PROTECT, related_name='chat_messages')
    content = models.TextField(blank=True, max_length=5000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['pk']
        indexes = [models.Index(fields=['conversation', 'created_at'], name='chat_msg_convo_time_idx')]


def chat_attachment_path(instance, filename):
    import uuid
    from pathlib import Path
    return f'chat/{instance.message_id}/{uuid.uuid4().hex}{Path(filename).suffix.lower()}'


class CustomForm(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT)
    name = models.CharField(max_length=150)
    target = models.CharField(max_length=20, default='general')
    draft = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=0)
    published = models.ForeignKey('CustomFormVersion', null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    active = models.BooleanField(default=True)
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'pk']


class CustomFormVersion(models.Model):
    form = models.ForeignKey(CustomForm, on_delete=models.PROTECT, related_name='versions')
    number = models.PositiveIntegerField()
    schema = models.JSONField()
    report_settings = models.JSONField(default=dict)
    report_revision = models.PositiveIntegerField(default=0)
    published_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    published_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-number']
        constraints = [models.UniqueConstraint(fields=['form', 'number'], name='unique_custom_form_version')]


class CustomFormSubmission(models.Model):
    form = models.ForeignKey(CustomForm, on_delete=models.PROTECT, related_name='submissions')
    form_version = models.ForeignKey(CustomFormVersion, on_delete=models.PROTECT)
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT)
    target_type = models.CharField(max_length=20)
    target_id = models.PositiveBigIntegerField(null=True, blank=True)
    target_label = models.CharField(max_length=300, blank=True)
    values = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=0)
    request_id = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')
    updated_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['form', 'created_by', 'request_id'], name='unique_custom_submission_request')]


class CustomFormAnswer(models.Model):
    submission = models.ForeignKey(CustomFormSubmission, on_delete=models.CASCADE, related_name='answers')
    key = models.CharField(max_length=50)
    text = models.TextField(blank=True)
    number = models.DecimalField(max_digits=24, decimal_places=8, null=True)
    date = models.DateField(null=True)
    time = models.TimeField(null=True)
    datetime = models.DateTimeField(null=True)
    boolean = models.BooleanField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['submission', 'key'], name='unique_custom_answer')]
        indexes = [models.Index(fields=['key', 'number'], name='custom_answer_number_idx')]


class CustomFormChoice(models.Model):
    answer = models.ForeignKey(CustomFormAnswer, on_delete=models.CASCADE, related_name='choices')
    value = models.CharField(max_length=200)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['answer', 'value'], name='unique_custom_answer_choice')]


class CustomFormRevision(models.Model):
    submission = models.ForeignKey(CustomFormSubmission, on_delete=models.PROTECT, related_name='history')
    values = models.JSONField()
    reason = models.CharField(max_length=1000, blank=True)
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)


def custom_form_file_path(instance, filename):
    import uuid
    from pathlib import Path
    return f'forms/{instance.form_id}/{uuid.uuid4().hex}{Path(filename).suffix.lower()}'


class CustomFormFile(models.Model):
    form = models.ForeignKey(CustomForm, on_delete=models.PROTECT)
    submission = models.ForeignKey(CustomFormSubmission, null=True, on_delete=models.PROTECT, related_name='files')
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT)
    uploaded_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    file = models.FileField(upload_to=custom_form_file_path)
    name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=150)
    size = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)


class ChatAttachment(models.Model):
    message = models.ForeignKey(ChatMessage, on_delete=models.CASCADE, related_name='attachments')
    file = models.FileField(upload_to=chat_attachment_path)
    original_name = models.CharField(max_length=255)
    size = models.PositiveBigIntegerField()
    content_type = models.CharField(max_length=100, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)


class InventoryProduct(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT)
    category = models.ForeignKey(ProductCategory, null=True, blank=True, on_delete=models.PROTECT, related_name='inventory_products')
    sku = models.CharField(max_length=80)
    name = models.CharField(max_length=200)
    unit = models.CharField(max_length=30, default='Piece')
    selling_price = models.DecimalField(max_digits=14, decimal_places=2)
    reorder_level = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    active = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        ordering = ['name','pk']
        constraints = [models.UniqueConstraint(models.functions.Lower('sku'),'organization',name='inventory_unique_org_sku'),models.CheckConstraint(condition=models.Q(selling_price__gte=0,reorder_level__gte=0),name='inventory_product_nonnegative')]


class InventoryStock(models.Model):
    product = models.ForeignKey(InventoryProduct, on_delete=models.PROTECT, related_name='stocks')
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    version = models.PositiveIntegerField(default=0)
    class Meta:
        constraints = [models.UniqueConstraint(fields=['product','branch'],name='inventory_unique_product_branch'),models.CheckConstraint(condition=models.Q(quantity__gte=0),name='inventory_stock_nonnegative')]


class StockMovement(models.Model):
    product = models.ForeignKey(InventoryProduct, on_delete=models.PROTECT)
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT)
    sale = models.ForeignKey(Sale, null=True, blank=True, on_delete=models.PROTECT)
    sale_version = models.PositiveIntegerField(null=True, blank=True)
    kind = models.CharField(max_length=20)
    quantity = models.DecimalField(max_digits=14, decimal_places=3)
    balance_after = models.DecimalField(max_digits=14, decimal_places=3)
    reason = models.CharField(max_length=1000)
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    request_id = models.UUIDField(null=True, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ['-created_at','-pk']
        constraints = [models.UniqueConstraint(fields=['branch','request_id'],name='inventory_adjustment_request'),models.UniqueConstraint(fields=['sale','sale_version','product'],name='inventory_sale_version_product')]
