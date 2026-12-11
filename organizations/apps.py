from django.apps import AppConfig


class OrganizationsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'organizations'

    def ready(self):
        from . import sms_events  # noqa: F401
        from . import notification_events  # noqa: F401
