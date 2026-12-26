from .base import *
import os,re
from pathlib import Path
DEBUG=False
ALLOWED_HOSTS=['127.0.0.1']
CSRF_TRUSTED_ORIGINS=[]
SESSION_COOKIE_NAME='sa_local_session'
CSRF_COOKIE_NAME='sa_local_csrf'
SESSION_COOKIE_HTTPONLY=True
SESSION_COOKIE_SAMESITE='Strict'
CSRF_COOKIE_SAMESITE='Strict'
X_FRAME_OPTIONS='SAMEORIGIN'
CELERY_TASK_DEFAULT_QUEUE=CELERY_TASK_DEFAULT_EXCHANGE=CELERY_TASK_DEFAULT_ROUTING_KEY='smartarchive_local'
_db=DATABASES['default']
if ([_db[x] for x in ('ENGINE','NAME','USER','HOST')]!=['django.db.backends.postgresql','smartarchive_local','smartarchive_local','127.0.0.1']
    or str(_db['PORT'])!='35432' or not re.fullmatch(r'redis://:[a-f0-9]{64}@127\.0\.0\.1:36379/0',REDIS_URL)
    or CELERY_BROKER_URL!=REDIS_URL or CELERY_RESULT_BACKEND!=REDIS_URL or CELERY_TASK_ALWAYS_EAGER
    or Path(MEDIA_ROOT).resolve()!=(Path(r'D:\SmartArchive_Local')/'private_media').resolve()
    or len(SECRET_KEY)<64):
    raise RuntimeError('Local isolation check failed')
