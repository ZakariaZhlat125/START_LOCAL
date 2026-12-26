from .base import *  # noqa: F401,F403

DEBUG = True
CELERY_TASK_ALWAYS_EAGER = env_bool("CELERY_TASK_ALWAYS_EAGER", False)

# Development and tests should not require a prebuilt manifest from collectstatic.
# Production keeps CompressedManifestStaticFilesStorage from base.py.
STORAGES = {
    **STORAGES,
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
# Django's development server serves static assets itself; skipping WhiteNoise
# avoids production manifest checks and duplicate static middleware in tests.
MIDDLEWARE = [
    item for item in MIDDLEWARE
    if item != "whitenoise.middleware.WhiteNoiseMiddleware"
]
