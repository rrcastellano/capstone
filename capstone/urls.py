"""
URL configuration for capstone project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.http import JsonResponse
from django.urls import path, include

from core import supabase_compat


def health_check(_request):
    return JsonResponse({'status': 'ok'})


urlpatterns = [
    path('health/', health_check, name='health_check'),
    # Camada de compatibilidade Supabase (GoTrue + PostgREST) para EVChargeLog_ALL
    path('auth/v1/token', supabase_compat.auth_token, name='compat_auth_token'),
    path('auth/v1/signup', supabase_compat.auth_signup, name='compat_auth_signup'),
    path('auth/v1/logout', supabase_compat.auth_logout, name='compat_auth_logout'),
    path('rest/v1/<str:table>', supabase_compat.rest_table, name='compat_rest_table'),
    path('admin/', admin.site.urls),
    path('i18n/', include('django.conf.urls.i18n')),
    path('', include('core.urls')),
]
