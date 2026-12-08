from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from organizations import views, auth_api

backend_patterns = [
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
