from django.db.models.signals import post_save
from django.dispatch import receiver
from .models import Customer, Inquiry, Sale, CustomerActivity, ProjectStageChange
from .sms_automation import queue_customer, queue_inquiry, queue_sale, queue_visit, queue_project


@receiver(post_save, sender=Customer, dispatch_uid='sms_customer_registered')
def customer_saved(sender, instance, created, raw=False, **kwargs):
    if created and not raw: queue_customer(instance)


@receiver(post_save, sender=Inquiry, dispatch_uid='sms_inquiry_registered')
def inquiry_saved(sender, instance, created, raw=False, **kwargs):
    if created and not raw: queue_inquiry(instance)


@receiver(post_save, sender=Sale, dispatch_uid='sms_sale_recorded')
def sale_saved(sender, instance, created, raw=False, **kwargs):
    if created and not raw: queue_sale(instance)


@receiver(post_save, sender=CustomerActivity, dispatch_uid='sms_visit_recorded')
def activity_saved(sender, instance, created, raw=False, **kwargs):
    if created and not raw: queue_visit(instance)


@receiver(post_save, sender=ProjectStageChange, dispatch_uid='sms_project_phase')
def phase_saved(sender, instance, created, raw=False, **kwargs):
    if created and not raw: queue_project(instance.project, instance.pk)
