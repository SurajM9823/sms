from django import forms
from .models import Organization, Branch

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
