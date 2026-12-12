from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.utils import timezone
from .models import Branch, Employee, User, Role, Designation, DailyReport, FieldReport


class BranchDetailsForm(forms.ModelForm):
    class Meta:
        model = Branch
        fields = ['name', 'code', 'email', 'phone', 'address', 'manager_name', 'status']

    def __init__(self, *args, organization, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.organization = organization

    def clean_code(self):
        code = self.cleaned_data['code']
        if Branch.objects.filter(organization=self.instance.organization, code=code).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError('This branch code is already in use.')
        return code


class AccountForm(UserCreationForm):
    class Meta:
        model = User
        fields = ['username', 'first_name', 'last_name', 'email']


class EmployeeDetailsForm(forms.ModelForm):
    branch = forms.ModelChoiceField(queryset=Branch.objects.none())
    role = forms.ModelChoiceField(queryset=Role.objects.none())
    first_name = forms.CharField(max_length=150)
    last_name = forms.CharField(max_length=150, required=False)
    email = forms.EmailField(required=False)
    status = forms.ChoiceField(choices=[('Active', 'Active'), ('Inactive', 'Inactive')])

    class Meta:
        model = Employee
        fields = ['employee_code', 'designation', 'phone', 'department', 'joined_on', 'date_of_birth', 'daily_report_required', 'address']

    def __init__(self, *args, branches, organization, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['branch'].queryset = branches
        self.fields['role'].queryset = Role.objects.filter(organization=organization)
        self.fields['designation'].queryset = Designation.objects.filter(organization=organization)

    def clean_date_of_birth(self):
        date = self.cleaned_data.get('date_of_birth')
        if date and date > timezone.localdate():
            raise forms.ValidationError('Date of birth cannot be in the future.')
        return date

    def clean(self):
        data = super().clean()
        if data.get('employee_code') and data.get('branch'):
            if Employee.objects.filter(user__branch=data['branch'], employee_code=data['employee_code']).exclude(pk=self.instance.pk).exists():
                self.add_error('employee_code', 'This employee code is already used in that branch.')
        return data



class DailyReportForm(forms.ModelForm):
    class Meta:
        model = DailyReport
        fields = ['employee', 'date', 'work_completed', 'work_pending', 'remarks']

    def __init__(self, *args, employees, linked=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['employee'].queryset = employees
        self.fields['work_completed'].required = not linked


class FieldReportForm(forms.ModelForm):
    class Meta:
        model = FieldReport
        fields = ['employee', 'date', 'customer_or_org', 'location', 'purpose', 'work_details', 'outcome', 'next_follow_up']

    def __init__(self, *args, employees, linked=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['employee'].queryset = employees
        for key in ['customer_or_org','location','purpose','work_details']:
            self.fields[key].required = not linked
