from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import path
from organizations import views

urlpatterns = [
    path('admin/', admin.site.urls),
    path('login/', auth_views.LoginView.as_view(template_name='registration/login.html'), name='login'),
    path('logout/', auth_views.LogoutView.as_view(), name='logout'),
    path('', views.dashboard, name='dashboard'),
    path('organization/', views.organization_edit, name='organization_edit'),
    path('branches/new/', views.branch_create, name='branch_create'),
]
