from django import forms
from django.contrib.auth.forms import UserCreationForm

from django.db import transaction
from .models import (
    Branch,
    BranchMembership,
    Designation,
    Employee,
    Organization,
    OrganizationAccess,
    OrganizationMembership,
    Role,
    User,
)

class OrganizationForm(forms.ModelForm):
    class Meta:
        model = Organization
        fields = ['name', 'email', 'phone', 'address']


class BranchForm(forms.ModelForm):
    class Meta:
        model = Branch
        fields = ['name', 'code', 'email', 'phone', 'address']
    def __init__(self, *args, organization, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.organization = organization
    def clean_code(self):
        code = self.cleaned_data['code']
        if Branch.objects.filter(organization=self.instance.organization, code=code).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError('This branch code is already used in your organization.')
        return code


class BranchUserForm(UserCreationForm):
    role = forms.ModelChoiceField(queryset=Role.objects.none())
    is_employee = forms.BooleanField(required=False, initial=True, label='Create employee profile')
    designation = forms.ModelChoiceField(queryset=Designation.objects.none(), required=False)
    phone = forms.CharField(max_length=30, required=False)
    joined_on = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    address = forms.CharField(required=False, widget=forms.Textarea)

    class Meta:
        model = User
        fields = ['username', 'first_name', 'last_name', 'email', 'role', 'password1', 'password2', 'is_employee', 'designation', 'phone', 'joined_on', 'address']

    def __init__(self, *args, branch, **kwargs):
        super().__init__(*args, **kwargs)
        self.branch = branch
        self.fields['role'].queryset = Role.objects.filter(organization=branch.organization)
        self.fields['designation'].queryset = Designation.objects.filter(organization=branch.organization)

    def clean(self):
        data = super().clean()
        if data.get('is_employee') and not data.get('designation'):
            self.add_error('designation', 'Select a designation for the employee.')
        return data

    @transaction.atomic
    def save(self, commit=True):
        user = super().save(commit=False)
        user.branch = self.branch
        user.is_organization_user = False
        if not commit:
            raise ValueError('Branch user creation requires commit=True.')
        user.save()
        BranchMembership.objects.get_or_create(user=user, branch=self.branch)
        OrganizationMembership.objects.get_or_create(user=user, organization=self.branch.organization)
        OrganizationAccess.objects.get_or_create(
            user=user, organization=self.branch.organization, branch=self.branch,
            permission="view_organization",
        )
        if self.cleaned_data["role"].can_manage_users:
            OrganizationAccess.objects.get_or_create(
                user=user, organization=self.branch.organization, branch=self.branch,
                permission="manage_employees",
            )
            OrganizationAccess.objects.get_or_create(
                user=user, organization=self.branch.organization, branch=self.branch,
                permission="manage_work",
            )
        if self.cleaned_data['is_employee']:
            Employee.objects.create(user=user, **{key: self.cleaned_data[key] for key in ['designation', 'phone', 'joined_on', 'address']})
        return user
