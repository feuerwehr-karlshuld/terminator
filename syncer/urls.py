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
    path("appointments/new/", views.appointment_create, name="appointment_create"),
    path("appointments/refresh/", views.refresh_calendar_view, name="refresh_calendar"),
    path("appointments/sync-all/", views.sync_all_view, name="sync_all"),
    path("appointments/check-remote/", views.check_remote_all_view, name="check_remote_all"),
    path("appointments/bulk/", views.bulk_action_view, name="bulk_action"),
    path("appointments/<int:pk>/", views.appointment_detail, name="appointment_detail"),
    path("appointments/<int:pk>/edit/", views.appointment_edit, name="appointment_edit"),
    path("appointments/<int:pk>/delete/", views.appointment_delete, name="appointment_delete"),
    path("appointments/<int:pk>/sync/", views.sync_single_view, name="sync_single"),
    path(
        "appointments/<int:pk>/delete-remote/",
        views.delete_remote_view,
        name="delete_remote",
    ),
    path(
        "appointments/<int:pk>/unlink-remote/",
        views.unlink_remote_view,
        name="unlink_remote",
    ),
    path(
        "appointments/<int:pk>/verify-remote/",
        views.verify_remote_view,
        name="verify_remote",
    ),
    path("profiles/", views.profiles_list, name="profiles_list"),
    path("profiles/apply-rules/", views.profiles_apply_rules_view, name="profiles_apply_rules"),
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
    path("data/", views.data_management_view, name="data_management"),
    path("data/export/", views.export_data_view, name="export_data"),
    path("data/import/", views.import_data_view, name="import_data"),
    path("data/redownload-images/", views.redownload_images_view, name="redownload_images"),
    path("media/<path:path>", views.serve_media_view, name="serve_media"),
]
