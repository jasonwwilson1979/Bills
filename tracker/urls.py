from django.urls import path

from . import views

urlpatterns = [
    path('', views.home, name='home'),
    path('api/state/', views.api_state, name='api_state'),
    path('api/sharing/', views.api_sharing, name='api_sharing'),
    path('api/sharing/select/', views.api_sharing_select, name='api_sharing_select'),
    path('api/chat/', views.api_chat, name='api_chat'),
    path('api/local-accounts/', views.api_local_accounts, name='api_local_accounts'),
    path('local/signup/', views.local_signup, name='local_signup'),
    path('local/login/', views.local_login, name='local_login'),
]
