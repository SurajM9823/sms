from django.contrib.auth.models import AbstractUser
from django.db import models

class User(AbstractUser):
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
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    address = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['organization', 'code'], name='unique_branch_code_per_org')]
    def __str__(self):
        return f'{self.name} ({self.organization})'
