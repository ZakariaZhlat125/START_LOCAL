from .base import *  # noqa: F401,F403

DEBUG = False
if SECRET_KEY == "development-only-change-me" or len(SECRET_KEY) < 40:
    raise RuntimeError("DJANGO_SECRET_KEY must be a strong secret in production.")
if not ALLOWED_HOSTS or ALLOWED_HOSTS == ["127.0.0.1", "localhost"]:
    raise RuntimeError("Set DJANGO_ALLOWED_HOSTS before production deployment.")
if DB_ENGINE in {"postgres", "postgresql", "django.db.backends.postgresql"} and os.getenv("DB_PASSWORD", "") in {"", "change-this-password"}:
    raise RuntimeError("Set a strong DB_PASSWORD before production deployment.")

SECURE_SSL_REDIRECT = env_bool("SECURE_SSL_REDIRECT", True)
# Secure cookies follow the TLS policy by default. This allows the included
# Docker Compose stack to be exercised over local HTTP while keeping secure
# defaults when deployed behind an HTTPS reverse proxy.
SESSION_COOKIE_SECURE = env_bool("SESSION_COOKIE_SECURE", SECURE_SSL_REDIRECT)
CSRF_COOKIE_SECURE = env_bool("CSRF_COOKIE_SECURE", SECURE_SSL_REDIRECT)
if SECURE_SSL_REDIRECT:
    SECURE_HSTS_SECONDS = 31_536_000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
else:
    SECURE_HSTS_SECONDS = 0
    SECURE_HSTS_INCLUDE_SUBDOMAINS = False
    SECURE_HSTS_PRELOAD = False
