from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from operations.views import RoleLoginView


urlpatterns = [
    path("system-admin/", admin.site.urls),
    path("login/", RoleLoginView.as_view(template_name="registration/login.html"), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("operations/", include("operations.urls")),
    path("", include("core.urls")),
]
