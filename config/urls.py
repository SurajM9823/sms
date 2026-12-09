from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from organizations import views, auth_api, workspace_api, sms_api, customer_api, inquiry_api, follow_up_api

backend_patterns = [
    path('workspace/follow-ups/', follow_up_api.follow_ups),
    path('workspace/follow-ups/<int:pk>/complete/', follow_up_api.complete),
    path('workspace/follow-ups/<int:pk>/reschedule/', follow_up_api.reschedule),
    path('workspace/follow-ups/<int:pk>/cancel/', follow_up_api.cancel),
    path('workspace/follow-ups/<int:pk>/history/', follow_up_api.history),
    path('workspace/inquiries/', inquiry_api.inquiries),
    path('workspace/inquiries/<int:pk>/stage/', inquiry_api.update_stage),
    path('workspace/inquiries/<int:pk>/stage-history/', inquiry_api.stage_history),
    path('workspace/customers/<int:pk>/activities/', inquiry_api.activities),
    path('workspace/customer-types/', customer_api.customer_types),
    path('workspace/customers/', customer_api.customers),
    path('workspace/customers/<int:pk>/', customer_api.customer_detail),
    path('workspace/sms/settings/', sms_api.settings),
    path('workspace/sms/credits/', sms_api.check_credits),
    path('workspace/sms/test/', sms_api.test_send),
    path('workspace/sms/attempts/', sms_api.attempts),
    path('workspace/bootstrap/', workspace_api.bootstrap),
    path('workspace/lookups/<str:kind>/', workspace_api.lookups),
    path('workspace/branches/', workspace_api.branches),
    path('workspace/branches/<int:pk>/', workspace_api.branch_detail),
    path('workspace/branches/<int:pk>/admins/', workspace_api.branch_admin),
    path('workspace/employees/', workspace_api.employees),
    path('workspace/employees/<int:pk>/', workspace_api.employee_detail),
    path('workspace/available-users/', workspace_api.available_users),
    path('workspace/reports/missing/', workspace_api.missing_reports),
    path('workspace/reports/<str:kind>/', workspace_api.reports),
    path('workspace/reports/<str:kind>/<int:pk>/', workspace_api.report_detail),
    path('auth/csrf/', auth_api.csrf, name='auth_csrf'),
    path('auth/login/', auth_api.sign_in, name='auth_login'),
    path('auth/me/', auth_api.me, name='auth_me'),
    path('auth/logout/', auth_api.sign_out, name='auth_logout'),
    path('admin/', admin.site.urls),
    path('login/', auth_views.LoginView.as_view(template_name='registration/login.html'), name='login'),
    path('logout/', auth_views.LogoutView.as_view(), name='logout'),
    path('', views.dashboard, name='dashboard'),
    path('organization/', views.organization_edit, name='organization_edit'),
    path('branches/<int:pk>/', views.branch_detail, name='branch_detail'),
    path('branches/<int:pk>/users/new/', views.branch_user_create, name='branch_user_create'),
    path('branches/<int:pk>/lookups/<str:kind>/', views.lookup_create, name='lookup_create'),
    path('branches/new/', views.branch_create, name='branch_create'),
]

urlpatterns = [path('api/', include(backend_patterns))]
