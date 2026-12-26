import os
from celery import Celery

# Tesseract/OpenMP and numerical libraries should not create nested native
# thread pools on top of the bounded document-level OCR workers.
for _thread_env in ("OMP_THREAD_LIMIT", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_thread_env, "1")
os.environ.setdefault("OMP_DYNAMIC", "FALSE")
os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.local_only"
app = Celery("smartarchive")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
