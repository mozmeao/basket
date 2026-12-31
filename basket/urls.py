from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from django.views.generic import TemplateView

from watchman import views as watchman_views

from basket.contact.api import contact_router
from basket.contact.intake_api import intake_router
from basket.contact.views import public_intake
from basket.news.api import api, news_router, user_router
from basket.news.views import fxa_callback, fxa_start

# NOTE: When adding any new URLs be sure to update `settings.OIDC_EXEMPT_URLS` if needed.

api.add_router("api/v1/news/", news_router)
api.add_router("api/v1/users/", user_router)
api.add_router("api/v1/contact/", contact_router)
api.add_router("api/v1/intake/", intake_router)

urlpatterns = [
    path("", TemplateView.as_view(template_name="home.html")),
    path("watchman/", watchman_views.dashboard, name="watchman.dashboard"),
    path("healthz/", watchman_views.ping, name="watchman.ping"),
    path("readiness/", watchman_views.status, name="watchman.status"),
    # Ahead of the ninja API so it isn't shadowed; a plain view, since it takes form posts and can redirect.
    path("api/v1/intake/public/<str:form_id>/", public_intake, name="intake.public"),
    path("", api.urls),
    path("news/", include("basket.news.urls")),
    path("fxa/", fxa_start),
    path("fxa/callback/", fxa_callback),
]

if settings.OIDC_ENABLE:
    urlpatterns.append(path("oidc/", include("mozilla_django_oidc.urls")))

admin.autodiscover()
urlpatterns.extend(
    [
        path("admin/", admin.site.urls),
    ],
)

if settings.UNITTEST:
    # Added to help test the 500 statsd metrics in unit tests.
    from django.views import defaults

    urlpatterns.extend(
        [
            path("500/", defaults.server_error),
        ]
    )
