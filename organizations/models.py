import uuid
from decimal import Decimal
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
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
    address = models.CharField(max_length=4096, blank=True)
    delivery_address = models.CharField(max_length=4096, blank=True)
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

class CustomerContact(models.Model):
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name='contact_people')
    name = models.CharField(max_length=200)
    role = models.CharField(max_length=100, blank=True)
    company = models.CharField(max_length=200, blank=True)
    address = models.CharField(max_length=4096, blank=True)
    phone_numbers = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ['name', 'pk']
        constraints = [models.UniqueConstraint('customer', models.functions.Lower('name'), models.functions.Lower('role'), models.functions.Lower('company'), name='unique_customer_contact_identity')]

    def clean(self):
        from .customer_api import normalize_mobile
        if not isinstance(self.phone_numbers, list) or len(self.phone_numbers)>20 or any(not isinstance(number,str) for number in self.phone_numbers):
            raise ValidationError('Contact phone numbers must be a list of up to 20 mobiles.')
        self.phone_numbers = list(dict.fromkeys(normalize_mobile(number) for number in self.phone_numbers))


class ClientFollowUpRecord(models.Model):
    organization = models.ForeignKey('Organization', on_delete=models.PROTECT)
    branch = models.ForeignKey('Branch', on_delete=models.PROTECT)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name='client_followup_records')
    company_name = models.CharField(max_length=200, blank=True)
    address = models.CharField(max_length=4096, blank=True)
    client_status = models.CharField(max_length=200, blank=True)
    project_type = models.CharField(max_length=200, blank=True)
    contacts = models.JSONField(default=list)
    remarks = models.TextField(max_length=4000)
    source_contact_text = models.TextField(max_length=2000, blank=True)
    source_phone_text = models.TextField(max_length=1000, blank=True)
    source_reference = models.CharField(max_length=100, blank=True)
    followed_at = models.DateTimeField(null=True, blank=True)
    scheduled_follow_up = models.OneToOneField('FollowUp', null=True, blank=True, on_delete=models.PROTECT, related_name='client_record')
    import_fingerprint = models.CharField(max_length=64)
    created_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='+')
    updated_by = models.ForeignKey('User', null=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['organization','branch','import_fingerprint'], name='unique_client_followup_import')]

    def clean(self):
        if self.customer_id and self.customer.organization_id!=self.organization_id:
            raise ValidationError('Choose a customer in this organization.')
        if self.branch_id and self.branch.organization_id!=self.organization_id:
            raise ValidationError('Choose a branch in this organization.')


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
    site_address = models.CharField(max_length=4096, blank=True)
    expected_items = models.JSONField(default=list, blank=True)
    expected_quantity = models.CharField(max_length=300, blank=True, default="")
    quantity_unit = models.CharField(max_length=200, blank=True)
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
    address = models.CharField(max_length=4096, blank=True)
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

class OrganizationGroup(models.Model):
    name = models.CharField(max_length=200)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='created_organization_groups')
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class GroupMembership(models.Model):
    group = models.ForeignKey(OrganizationGroup, on_delete=models.CASCADE, related_name='memberships')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='group_memberships')
    role = models.CharField(max_length=10, choices=[('admin', 'Administrator'), ('viewer', 'Reporting viewer')])

    class Meta:
        constraints = [models.UniqueConstraint(fields=['group', 'user'], name='unique_group_membership')]


class Organization(models.Model):
    owner = models.ForeignKey(User, on_delete=models.PROTECT, related_name='owned_organizations')
    group = models.ForeignKey(OrganizationGroup, null=True, blank=True, on_delete=models.PROTECT, related_name='organizations')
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


class OrganizationAccess(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='organization_access')
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='access_assignments')
    branch = models.ForeignKey(Branch, null=True, blank=True, on_delete=models.CASCADE)
    role = models.CharField(max_length=10, choices=[('admin', 'Administrator'), ('manager', 'Branch manager'), ('viewer', 'Reporting viewer')])

    def clean(self):
        if self.branch_id and self.branch.organization_id != self.organization_id:
            raise ValidationError('Branch must belong to the selected organization.')
        if self.role == 'manager' and not self.branch_id:
            raise ValidationError('A branch manager must have a branch.')
        if self.role == 'admin' and self.branch_id:
            raise ValidationError('Organization administrators cannot be restricted to one branch.')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'organization'], name='unique_organization_access')]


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
    location = models.CharField(max_length=4096, blank=True)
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
    location = models.CharField(max_length=4096, blank=True)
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


WEEKDAY_CODES = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')


class WorkSchedule(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='work_schedules')
    branch = models.ForeignKey(Branch, null=True, blank=True, on_delete=models.CASCADE, related_name='work_schedules')
    weekly_off_days = models.JSONField(default=list, blank=True)
    daily_report_deadline_enabled = models.BooleanField(default=True)
    daily_report_deadline_time = models.CharField(max_length=5, default='18:00')
    auto_birthday_sms_time = models.CharField(max_length=5, default='09:00')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='updated_work_schedules')

    class Meta:
        ordering = ['branch_id', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['organization'],
                condition=models.Q(branch__isnull=True),
                name='unique_org_default_work_schedule',
            ),
            models.UniqueConstraint(
                fields=['organization', 'branch'],
                condition=models.Q(branch__isnull=False),
                name='unique_branch_work_schedule',
            ),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.branch_id and self.organization_id and self.branch.organization_id != self.organization_id:
            raise ValidationError({'branch': 'Choose a branch in your organization.'})
        if not isinstance(self.weekly_off_days, list):
            raise ValidationError({'weekly_off_days': 'Weekly off days must be a list.'})
        invalid = [day for day in self.weekly_off_days if not isinstance(day, str) or day not in WEEKDAY_CODES]
        if invalid:
            raise ValidationError({'weekly_off_days': 'Use canonical weekday codes: mon, tue, wed, thu, fri, sat, sun.'})
        seen = set(self.weekly_off_days)
        self.weekly_off_days = [day for day in WEEKDAY_CODES if day in seen]

    def __str__(self):
        target = self.branch.name if self.branch_id else 'Organization default'
        return f'{self.organization} — {target}'


class Holiday(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='holidays')
    branch = models.ForeignKey(Branch, null=True, blank=True, on_delete=models.CASCADE, related_name='holidays')
    date = models.DateField(db_index=True)
    name = models.CharField(max_length=150)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='created_holidays')
    updated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='updated_holidays')

    class Meta:
        ordering = ['date', 'branch_id', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'date'],
                condition=models.Q(branch__isnull=True),
                name='unique_org_holiday_date',
            ),
            models.UniqueConstraint(
                fields=['organization', 'branch', 'date'],
                condition=models.Q(branch__isnull=False),
                name='unique_branch_holiday_date',
            ),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.branch_id and self.organization_id and self.branch.organization_id != self.organization_id:
            raise ValidationError({'branch': 'Choose a branch in your organization.'})
        if isinstance(self.name, str):
            self.name = self.name.strip()
        if not self.name:
            raise ValidationError({'name': 'Holiday name is required.'})

    def __str__(self):
        scope_label = self.branch.name if self.branch_id else 'All branches'
        return f'{self.date} — {self.name} ({scope_label})'


class LeaveType(models.Model):
    ALLOCATION_MODES = [
        ('opening', 'Opening annual allocation'),
        ('monthly_accrual', 'Monthly accrual'),
    ]

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='leave_types')
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=30)
    description = models.TextField(max_length=500, blank=True)
    is_paid = models.BooleanField(default=True)
    allocation_mode = models.CharField(max_length=20, choices=ALLOCATION_MODES, default='opening')
    annual_quota = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.00'))
    monthly_accrual_rate = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    prorate_on_join = models.BooleanField(default=True)
    prorate_on_exit = models.BooleanField(default=False)
    probation_days = models.PositiveSmallIntegerField(default=0)
    allow_during_probation = models.BooleanField(default=True)
    carry_forward_limit = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.00'))
    carry_forward_expiry_months = models.PositiveSmallIntegerField(null=True, blank=True)
    allow_negative_balance = models.BooleanField(default=False)
    max_negative_balance = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.00'))
    advance_notice_days = models.PositiveSmallIntegerField(default=0)
    max_consecutive_days = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    requires_attachment = models.BooleanField(default=False)
    attachment_required_after_days = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    allow_half_day = models.BooleanField(default=True)
    count_intervening_non_working_days = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='created_leave_types')
    updated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='updated_leave_types')

    class Meta:
        ordering = ['name', 'pk']
        constraints = [
            models.UniqueConstraint(models.functions.Lower('name'), 'organization', name='unique_leave_type_name_per_org'),
            models.UniqueConstraint(models.functions.Lower('code'), 'organization', name='unique_leave_type_code_per_org'),
            models.CheckConstraint(condition=models.Q(annual_quota__gte=0), name='leave_type_annual_quota_non_negative'),
            models.CheckConstraint(condition=models.Q(carry_forward_limit__gte=0), name='leave_type_carry_forward_non_negative'),
            models.CheckConstraint(condition=models.Q(max_negative_balance__gte=0), name='leave_type_max_negative_non_negative'),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError
        if isinstance(self.name, str):
            self.name = self.name.strip()
        if isinstance(self.code, str):
            self.code = self.code.strip().upper()
        if not self.name:
            raise ValidationError({'name': 'Leave type name is required.'})
        if not self.code:
            raise ValidationError({'code': 'Leave type code is required.'})
        if self.annual_quota is not None and self.annual_quota < 0:
            raise ValidationError({'annual_quota': 'Annual quota cannot be negative.'})
        if self.monthly_accrual_rate is not None and self.monthly_accrual_rate < 0:
            raise ValidationError({'monthly_accrual_rate': 'Monthly accrual rate cannot be negative.'})
        if self.carry_forward_limit is not None and self.carry_forward_limit < 0:
            raise ValidationError({'carry_forward_limit': 'Carry-forward limit cannot be negative.'})
        if self.max_negative_balance is not None and self.max_negative_balance < 0:
            raise ValidationError({'max_negative_balance': 'Negative balance limit cannot be negative.'})
        if self.max_consecutive_days is not None and self.max_consecutive_days <= 0:
            raise ValidationError({'max_consecutive_days': 'Maximum consecutive days must be greater than zero.'})
        if self.attachment_required_after_days is not None and self.attachment_required_after_days < 0:
            raise ValidationError({'attachment_required_after_days': 'Attachment day threshold cannot be negative.'})

    def __str__(self):
        return f'{self.name} ({self.code})'


class LeavePolicyAssignment(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='leave_policy_assignments')
    leave_type = models.ForeignKey(LeaveType, null=True, blank=True, on_delete=models.CASCADE, related_name='assignments')
    branch = models.ForeignKey(Branch, null=True, blank=True, on_delete=models.CASCADE, related_name='leave_policy_assignments')
    employee = models.ForeignKey(Employee, null=True, blank=True, on_delete=models.CASCADE, related_name='leave_policy_assignments')
    effective_from = models.DateField(null=True, blank=True)
    effective_to = models.DateField(null=True, blank=True)

    annual_quota_override = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    allocation_mode_override = models.CharField(max_length=20, choices=LeaveType.ALLOCATION_MODES, blank=True)
    monthly_accrual_rate_override = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    prorate_on_join_override = models.BooleanField(null=True, blank=True)
    prorate_on_exit_override = models.BooleanField(null=True, blank=True)
    probation_days_override = models.PositiveSmallIntegerField(null=True, blank=True)
    allow_during_probation_override = models.BooleanField(null=True, blank=True)
    carry_forward_limit_override = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    carry_forward_expiry_months_override = models.PositiveSmallIntegerField(null=True, blank=True)
    allow_negative_balance_override = models.BooleanField(null=True, blank=True)
    max_negative_balance_override = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    advance_notice_days_override = models.PositiveSmallIntegerField(null=True, blank=True)
    max_consecutive_days_override = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    requires_attachment_override = models.BooleanField(null=True, blank=True)
    attachment_required_after_days_override = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    allow_half_day_override = models.BooleanField(null=True, blank=True)
    count_intervening_non_working_days_override = models.BooleanField(null=True, blank=True)
    weekly_off_days_override = models.JSONField(null=True, blank=True)

    primary_approver = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='primary_leave_approvals')
    alternative_approver = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='alternative_leave_approvals')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='created_leave_assignments')
    updated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='updated_leave_assignments')

    class Meta:
        ordering = ['branch_id', 'employee_id', 'leave_type_id', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=(
                    (models.Q(branch__isnull=False) & models.Q(employee__isnull=True))
                    | (models.Q(branch__isnull=True) & models.Q(employee__isnull=False))
                ),
                name='leave_assignment_single_target_scope',
            ),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError
        has_branch = self.branch_id is not None
        has_employee = self.employee_id is not None
        if has_branch == has_employee:
            raise ValidationError('Choose either a branch or an employee for a policy assignment.')
        if has_branch and self.organization_id and self.branch.organization_id != self.organization_id:
            raise ValidationError({'branch': 'Choose a branch in your organization.'})
        if has_employee and self.organization_id and self.employee.user.branch.organization_id != self.organization_id:
            raise ValidationError({'employee': 'Choose an employee in your organization.'})
        if self.leave_type_id and self.organization_id and self.leave_type.organization_id != self.organization_id:
            raise ValidationError({'leave_type': 'Choose a leave type in your organization.'})
        if self.effective_from and self.effective_to and self.effective_from > self.effective_to:
            raise ValidationError({'effective_to': 'Effective end date must be on or after the start date.'})
        if self.weekly_off_days_override is not None:
            if not isinstance(self.weekly_off_days_override, list):
                raise ValidationError({'weekly_off_days_override': 'Weekly off days override must be a list.'})
            invalid = [d for d in self.weekly_off_days_override if not isinstance(d, str) or d not in WEEKDAY_CODES]
            if invalid:
                raise ValidationError({'weekly_off_days_override': 'Use canonical weekday codes: mon, tue, wed, thu, fri, sat, sun.'})
            seen = set(self.weekly_off_days_override)
            self.weekly_off_days_override = [d for d in WEEKDAY_CODES if d in seen]

        for field_name in ('annual_quota_override', 'monthly_accrual_rate_override', 'carry_forward_limit_override', 'max_negative_balance_override', 'attachment_required_after_days_override'):
            val = getattr(self, field_name)
            if val is not None and val < 0:
                raise ValidationError({field_name: 'Value cannot be negative.'})
        if self.max_consecutive_days_override is not None and self.max_consecutive_days_override <= 0:
            raise ValidationError({'max_consecutive_days_override': 'Maximum consecutive days must be greater than zero.'})

        for approver_field in ('primary_approver', 'alternative_approver'):
            approver = getattr(self, approver_field)
            if approver is not None:
                in_org = (
                    (self.organization_id and approver.pk == self.organization.owner_id and approver.is_organization_user)
                    or (approver.branch_id and approver.branch.organization_id == self.organization_id)
                )
                if not in_org:
                    raise ValidationError({approver_field: 'Approver must belong to your organization.'})
                if not approver.is_active:
                    raise ValidationError({approver_field: 'Choose an active user account as approver.'})
                if has_employee and approver.pk == self.employee.user_id:
                    raise ValidationError({approver_field: 'An employee cannot be assigned as their own leave approver.'})

        if self.primary_approver_id and self.alternative_approver_id and self.primary_approver_id == self.alternative_approver_id:
            raise ValidationError({'alternative_approver': 'Alternative approver must differ from the primary approver.'})

    def __str__(self):
        target = self.branch.name if self.branch_id else str(self.employee)
        lt = self.leave_type.name if self.leave_type_id else 'All leave types'
        return f'{target} — {lt}'


class LeaveBalance(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='leave_balances')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='leave_balances')
    leave_type = models.ForeignKey(LeaveType, on_delete=models.CASCADE, related_name='balances')
    leave_year = models.PositiveIntegerField()

    opening_balance = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal('0.00'))
    accrued = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal('0.00'))
    used = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal('0.00'))
    pending = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal('0.00'))
    adjusted = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal('0.00'))
    carried_forward = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal('0.00'))
    expired = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal('0.00'))

    version = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-leave_year', 'employee__user__first_name', 'leave_type__name', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'employee', 'leave_type', 'leave_year'],
                name='unique_leave_balance_per_year',
            ),
            models.CheckConstraint(condition=models.Q(opening_balance__gte=0), name='leave_balance_opening_non_negative'),
            models.CheckConstraint(condition=models.Q(accrued__gte=0), name='leave_balance_accrued_non_negative'),
            models.CheckConstraint(condition=models.Q(used__gte=0), name='leave_balance_used_non_negative'),
            models.CheckConstraint(condition=models.Q(pending__gte=0), name='leave_balance_pending_non_negative'),
            models.CheckConstraint(condition=models.Q(carried_forward__gte=0), name='leave_balance_carry_forward_non_negative'),
            models.CheckConstraint(condition=models.Q(expired__gte=0), name='leave_balance_expired_non_negative'),
        ]

    @property
    def available_balance(self):
        return (
            self.opening_balance
            + self.accrued
            + self.carried_forward
            + self.adjusted
            - self.used
            - self.pending
            - self.expired
        ).quantize(Decimal('0.01'))

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.leave_year is not None and (self.leave_year < 2000 or self.leave_year > 2100):
            raise ValidationError({'leave_year': 'Leave year must be between 2000 and 2100.'})
        if self.employee_id and self.organization_id and self.employee.user.branch.organization_id != self.organization_id:
            raise ValidationError({'employee': 'Employee must belong to the same organization.'})
        if self.leave_type_id and self.organization_id and self.leave_type.organization_id != self.organization_id:
            raise ValidationError({'leave_type': 'Leave type must belong to the same organization.'})

    def __str__(self):
        return f'{self.employee} — {self.leave_type.code} ({self.leave_year}): {self.available_balance}'


class ImmutableLeaveLedgerQuerySet(models.QuerySet):
    def update(self, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError('Leave ledger entries are immutable and cannot be updated.')

    def delete(self):
        from django.core.exceptions import ValidationError
        raise ValidationError('Leave ledger entries are immutable and cannot be deleted.')


class ImmutableLeaveLedgerManager(models.Manager):
    def get_queryset(self):
        return ImmutableLeaveLedgerQuerySet(self.model, using=self._db)


class LeaveLedgerEntry(models.Model):
    TRANSACTION_TYPES = [
        ('opening', 'Opening Allocation'),
        ('accrual', 'Monthly Accrual'),
        ('adjustment', 'Manual Adjustment'),
        ('approved_usage', 'Approved Leave Usage'),
        ('cancellation_reversal', 'Cancellation Reversal'),
        ('carry_forward', 'Carry Forward'),
        ('expiry', 'Carry-Forward Expiry'),
        ('historical_entry', 'Historical Leave Entry'),
    ]

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='leave_ledger_entries')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='leave_ledger_entries')
    leave_type = models.ForeignKey(LeaveType, on_delete=models.CASCADE, related_name='ledger_entries')
    leave_year = models.PositiveIntegerField()

    transaction_type = models.CharField(max_length=30, choices=TRANSACTION_TYPES)
    amount = models.DecimalField(max_digits=7, decimal_places=2)
    balance_after = models.DecimalField(max_digits=7, decimal_places=2)
    reference_code = models.CharField(max_length=80, blank=True)

    is_historical = models.BooleanField(default=False)
    historical_start_date = models.DateField(null=True, blank=True)
    historical_end_date = models.DateField(null=True, blank=True)

    reason = models.TextField(max_length=1000)
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='created_leave_ledger_entries')
    created_at = models.DateTimeField(auto_now_add=True)

    objects = ImmutableLeaveLedgerManager()

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'employee', 'leave_type', 'leave_year', 'transaction_type', 'reference_code'],
                condition=models.Q(transaction_type__in=['opening', 'accrual']) & ~models.Q(reference_code=''),
                name='unique_leave_period_allocation_entry',
            ),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError
        if isinstance(self.reason, str):
            self.reason = self.reason.strip()
        if not self.reason:
            raise ValidationError({'reason': 'Reason is required for every leave ledger transaction.'})
        if self.employee_id and self.organization_id and self.employee.user.branch.organization_id != self.organization_id:
            raise ValidationError({'employee': 'Employee must belong to the same organization.'})
        if self.leave_type_id and self.organization_id and self.leave_type.organization_id != self.organization_id:
            raise ValidationError({'leave_type': 'Leave type must belong to the same organization.'})
        if self.is_historical:
            if not self.historical_start_date or not self.historical_end_date:
                raise ValidationError('Historical start and end dates are required for historical leave entries.')
            if self.historical_start_date > self.historical_end_date:
                raise ValidationError({'historical_end_date': 'Historical end date must be on or after start date.'})

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        if self.pk is not None and not self._state.adding:
            raise ValidationError('Leave ledger entries are immutable and cannot be modified.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError('Leave ledger entries are immutable and cannot be deleted.')

    def __str__(self):
        return f'{self.employee} {self.leave_type.code} {self.transaction_type} {self.amount:+} -> {self.balance_after}'


def leave_attachment_path(instance, filename):
    from pathlib import Path
    return f'leave/{instance.organization_id}/{uuid.uuid4().hex}{Path(filename).suffix.lower()}'


class LeaveRequest(models.Model):
    DURATION_TYPES = [
        ('full_day', 'Full Day'),
        ('half_day', 'Half Day'),
    ]
    HALF_DAY_SESSIONS = [
        ('morning', 'Morning'),
        ('afternoon', 'Afternoon'),
    ]
    STATUSES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('returned', 'Returned'),
        ('cancellation_requested', 'Cancellation Requested'),
        ('cancelled', 'Cancelled'),
    ]

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='leave_requests')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='leave_requests')
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT, related_name='leave_requests')
    leave_type = models.ForeignKey(LeaveType, on_delete=models.PROTECT, related_name='leave_requests')

    start_date = models.DateField()
    end_date = models.DateField()
    duration_type = models.CharField(max_length=12, choices=DURATION_TYPES, default='full_day')
    half_day_session = models.CharField(max_length=12, choices=HALF_DAY_SESSIONS, blank=True)

    calculated_days = models.DecimalField(max_digits=7, decimal_places=2)
    working_days_count = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal('0.00'))
    excluded_holidays_count = models.PositiveIntegerField(default=0)
    excluded_weekly_offs_count = models.PositiveIntegerField(default=0)

    reason = models.TextField(max_length=2000)
    status = models.CharField(max_length=24, choices=STATUSES, default='pending')

    # Frozen policy rules and day-by-day breakdown snapshot captured at submission/approval;
    # subsequent policy edits never rewrite historical approved leave calculations, and finalized
    # payroll periods are never silently altered by leave cancellations or reversals.
    policy_snapshot = models.JSONField(default=dict)

    assigned_approver = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='assigned_leave_requests')
    delegated_approver = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='delegated_leave_requests')
    reviewed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='reviewed_leave_requests')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    decision_reason = models.TextField(max_length=2000, blank=True)

    is_payroll_finalized = models.BooleanField(default=False)
    payroll_finalized_at = models.DateTimeField(null=True, blank=True)
    payroll_finalized_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='finalized_leave_requests',
    )
    payroll_lock_note = models.TextField(max_length=2000, blank=True)

    request_id = models.UUIDField(default=uuid.uuid4)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [
            models.UniqueConstraint(fields=['organization', 'request_id'], name='unique_leave_request_id_per_org'),
            models.CheckConstraint(condition=models.Q(calculated_days__gt=0), name='leave_request_calculated_days_positive'),
            models.CheckConstraint(condition=models.Q(start_date__lte=models.F('end_date')), name='leave_request_valid_date_range'),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError
        if isinstance(self.reason, str):
            self.reason = self.reason.strip()
        if not self.reason:
            raise ValidationError({'reason': 'Reason is required for a leave request.'})
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValidationError({'end_date': 'End date must be on or after start date.'})
        if self.duration_type == 'half_day':
            if self.start_date and self.end_date and self.start_date != self.end_date:
                raise ValidationError({'end_date': 'Half-day leave must start and end on the same date.'})
            if self.half_day_session not in ('morning', 'afternoon'):
                raise ValidationError({'half_day_session': 'Select Morning or Afternoon session for half-day leave.'})
        else:
            self.half_day_session = ''
        if self.employee_id and self.organization_id and self.employee.user.branch.organization_id != self.organization_id:
            raise ValidationError({'employee': 'Employee must belong to the same organization.'})
        if self.leave_type_id and self.organization_id and self.leave_type.organization_id != self.organization_id:
            raise ValidationError({'leave_type': 'Leave type must belong to the same organization.'})
        if self.employee_id:
            if self.assigned_approver_id == self.employee.user_id:
                raise ValidationError({'assigned_approver': 'Self-approval is not permitted.'})
            if self.delegated_approver_id == self.employee.user_id:
                raise ValidationError({'delegated_approver': 'Self-approval delegation is not permitted.'})

    def __str__(self):
        return f'{self.employee} · {self.leave_type.code} ({self.start_date}..{self.end_date}) [{self.status}]'


class LeaveAttachment(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='leave_attachments')
    leave_request = models.ForeignKey(LeaveRequest, on_delete=models.CASCADE, related_name='attachments')
    file = models.FileField(upload_to=leave_attachment_path)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120, blank=True)
    file_size = models.PositiveBigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True)
    uploaded_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='uploaded_leave_attachments')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']

    def __str__(self):
        return f'{self.original_name} ({self.leave_request_id})'


class ImmutableLeaveEventQuerySet(models.QuerySet):
    def update(self, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError('Leave events are immutable and cannot be updated.')

    def delete(self):
        from django.core.exceptions import ValidationError
        raise ValidationError('Leave events are immutable and cannot be deleted.')


class ImmutableLeaveEventManager(models.Manager):
    def get_queryset(self):
        return ImmutableLeaveEventQuerySet(self.model, using=self._db)


class LeaveEvent(models.Model):
    ACTIONS = [(v, v) for v in [
        'submitted',
        'resubmitted',
        'approved',
        'rejected',
        'returned',
        'withdrawn',
        'cancellation_requested',
        'cancellation_approved',
        'cancellation_rejected',
        'delegated',
        'payroll_finalized',
        'payroll_correction',
    ]]

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='leave_events')
    leave_request = models.ForeignKey(LeaveRequest, on_delete=models.CASCADE, related_name='events')
    actor = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='leave_events')
    action = models.CharField(max_length=32, choices=ACTIONS)
    from_status = models.CharField(max_length=24, blank=True)
    to_status = models.CharField(max_length=24)
    reason = models.TextField(max_length=2000, blank=True)
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = ImmutableLeaveEventManager()

    class Meta:
        ordering = ['created_at', 'pk']

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        if self.pk is not None and not self._state.adding:
            raise ValidationError('Leave events are immutable and cannot be modified.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError('Leave events are immutable and cannot be deleted.')

    def __str__(self):
        return f'Leave #{self.leave_request_id}: {self.action} ({self.from_status} -> {self.to_status})'
