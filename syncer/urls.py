"""URL routes for syncer web UI."""
from django.contrib.auth import views as auth_views
from django.urls import path

from . import views

urlpatterns = [
    path(
        "login/",
        auth_views.LoginView.as_view(template_name="syncer/login.html"),
        name="login",
    ),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("", views.appointments_list, name="appointments_list"),
    path("appointments/refresh/", views.refresh_calendar_view, name="refresh_calendar"),
    path("appointments/sync-all/", views.sync_all_view, name="sync_all"),
    path("appointments/bulk/", views.bulk_action_view, name="bulk_action"),
    path("appointments/<int:pk>/", views.appointment_detail, name="appointment_detail"),
    path("appointments/<int:pk>/sync/", views.sync_single_view, name="sync_single"),
    path(
        "appointments/<int:pk>/delete-remote/",
        views.delete_remote_view,
        name="delete_remote",
    ),
    path(
        "appointments/<int:pk>/verify-remote/",
        views.verify_remote_view,
        name="verify_remote",
    ),
    path("profiles/", views.profiles_list, name="profiles_list"),
    path("profiles/new/", views.profile_edit, name="profile_create"),
    path("profiles/<int:pk>/", views.profile_edit, name="profile_edit"),
    path("profiles/<int:pk>/delete/", views.profile_delete, name="profile_delete"),
    path("connections/", views.connections_view, name="connections"),
    path(
        "connections/<str:target>/",
        views.connection_action_view,
        name="connection_action",
    ),
    path("filer/browse/", views.filer_browse_view, name="filer_browse"),
    path("filer/proxy/", views.filer_proxy_view, name="filer_proxy"),
    path("media/<path:path>", views.serve_media_view, name="serve_media"),
]
