OCR_KEYS = set('SEPARATOR_BARCODE SEPARATOR_PAGE_POLICY BARCODE_SCAN_DPI BARCODE_RETRY_DPI BARCODE_FINAL_DPI BARCODE_RESCUE_DPI BARCODE_SCAN_WORKERS BARCODE_SCAN_PARALLEL_MIN_PAGES BARCODE_CACHE_ENABLED PDF_SPLIT_FAST_SAVE OCR_LANGUAGES OCR_DPI_STEPS OCR_PSM_MODES OCR_TIMEOUT_SECONDS OCR_MAX_PIXELS OCR_AUTO_APPROVAL_MIN_RUNS OCR_LABEL_FOCUS_ENABLED OCR_MIN_WORD_CONFIDENCE OCR_MIN_SUPPORT_CONFIDENCE OCR_DOCUMENT_WORKERS OCR_EXECUTION_MODE FAST_SERIAL_ENABLED OCR_CACHE_ENABLED OCR_CACHE_TTL_DAYS QUALITY_VERIFY_PDF_PAGE_COUNT PDF_MAX_PIXELS PROCESSING_PROGRESS_EVERY TESSERACT_CMD MAX_UPLOAD_SIZE_MB MAX_BATCH_FILES MAX_BATCH_SIZE_MB'.split())
import os,sys,subprocess,json,re,secrets,shutil,time,webbrowser,threading
from pathlib import Path
from snapshot import files,digest,linked
HERE=Path(__file__).resolve().parent
DEV=Path(r'D:\SmartArchive_V3_DEV')
ROOT=Path(r'D:\SmartArchive_Local')
PYTHON=ROOT/'.venv/Scripts/python.exe'
NAME='smartarchive_local'
URL='http://127.0.0.1:18080/'
def need(ok,msg):
    if not ok: raise RuntimeError(msg)
def environment(keys,root):
    return {**{k:v for k,v in keys.items() if k in OCR_KEYS},
        'DJANGO_SETTINGS_MODULE':'config.settings.local_only','DJANGO_SECRET_KEY':secrets.token_hex(48),
        'DJANGO_DEBUG':'false','DJANGO_ALLOWED_HOSTS':'127.0.0.1','DB_ENGINE':'postgresql',
        'DB_NAME':NAME,'DB_USER':NAME,'DB_HOST':'127.0.0.1','DB_PORT':'35432',
        'DB_PASSWORD':secrets.token_hex(32),'REDIS_URL':'redis://:'+secrets.token_hex(32)+'@127.0.0.1:36379/0',
        'PRIVATE_MEDIA_ROOT':str(root/'private_media'),'CELERY_TASK_ALWAYS_EAGER':'false',
        'COMPOSE_PROJECT_NAME':'salocal'+secrets.token_hex(6)}
def compose(e):
    pw=e['REDIS_URL'].split(':')[2].split('@')[0]
    return {'services':{
      'db':{'image':'postgres:16-alpine','ports':['127.0.0.1:35432:5432'],
        'environment':{'POSTGRES_DB':NAME,'POSTGRES_USER':NAME,'POSTGRES_PASSWORD':'${DB_PASSWORD}'},
        'volumes':['database:/var/lib/postgresql/data'],
        'healthcheck':{'test':['CMD','pg_isready','-U',NAME,'-d',NAME],'interval':'3s','retries':30}},
      'redis':{'image':'redis:7-alpine','ports':['127.0.0.1:36379:6379'],
        'command':['redis-server','--appendonly','yes','--requirepass',pw],
        'volumes':['queue:/data'],'environment':{'REDISCLI_AUTH':pw},
        'healthcheck':{'test':['CMD','redis-cli','ping'],'interval':'3s','retries':30}}},
      'volumes':{'database':{},'queue':{}}}
def copy_source(src,dst,refs):
    seen=set()
    for f in files(src):
        n=f.relative_to(src).as_posix()
        if n=='config/settings/v3_dev.py':continue
        data=f.read_bytes()
        if n in refs:need(digest(data)==refs[n],'Source mismatch '+n)
        if n in ('manage.py','config/wsgi.py','config/asgi.py','config/celery.py'):
            data=data.replace(b'config.settings.v3_dev',b'config.settings.local_only')
        if n.endswith('.py'):compile(data,n,'exec')
        p=dst/n
        p.parent.mkdir(exist_ok=True,parents=True)
        p.write_bytes(data)
        seen.add(n)
    need(set(refs).union({'manage.py','config/settings/base.py','config/celery.py','requirements.txt'})<=seen,'Incomplete source')
def prepare():
    from dotenv import dotenv_values
    need(DEV.resolve()==DEV and (DEV/'.dev-ready').is_file(),'DEV source unavailable')
    ROOT.mkdir()
    copy_source(DEV,ROOT,json.loads((HERE/'reference_hashes.json').read_text()))
    for n in ['private_media','staticfiles','logs']:(ROOT/n).mkdir()
    shutil.copyfile(HERE/'settings_template.py',ROOT/'config/settings/local_only.py')
    for n in ['local.py','snapshot.py','START_LOCAL.bat','CREATE_ADMIN.bat','STOP_SERVICES.bat','SETUP_LOCAL.bat']:
        shutil.copyfile(HERE/n,ROOT/n)
    e=environment(dotenv_values(DEV/'.env',interpolate=False),ROOT)
    (ROOT/'local.json').write_text(json.dumps(e),encoding='utf8')
    (ROOT/'compose.json').write_text(json.dumps(compose(e)),encoding='utf8')
    pins=subprocess.check_output([sys.executable,'-m','pip','freeze'],cwd=DEV,text=True)
    (ROOT/'pins.txt').write_text('\n'.join(x for x in pins.splitlines() if re.fullmatch(r'[A-Za-z0-9_.-]+==[^\s;]+',x) and not x.lower().startswith('waitress==')),encoding='utf8')
    (ROOT/'.prepared').touch()
def run(*args):
    subprocess.run(list(args),env=ENV,cwd=ROOT,check=True)
def start_web():
    from django.core.wsgi import get_wsgi_application
    from waitress import serve
    app=get_wsgi_application()
    def browser():
        import urllib.request
        client=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for i in range(40):
            try:
                with client.open(URL,timeout=2) as r:
                    if r.geturl().startswith(URL): webbrowser.open(URL)
                return
            except Exception:time.sleep(.5)
    threading.Thread(target=browser,daemon=True).start()
    print(URL,flush=True)
    serve(app,host='127.0.0.1',port=18080,max_request_body_size=3*1024**3,threads=4)
def main(action):
    global ENV
    need(os.name=='nt' and ROOT.resolve()==ROOT,'Windows local folder required')
    if action=='setup' and not ROOT.exists():prepare()
    need((ROOT/'.prepared').is_file() and not linked(ROOT),'Incomplete installation. Keep existing folder intact.')
    if HERE!=ROOT:
        return run_external(action)
    e=json.loads((ROOT/'local.json').read_text(encoding='utf8'))
    need(re.fullmatch('salocal[0-9a-f]{12}',e['COMPOSE_PROJECT_NAME']) and json.loads((ROOT/'compose.json').read_text())==compose(e),'Local configuration changed')
    ENV={k:v for k,v in os.environ.items() if k.upper() in 'PATH SYSTEMROOT USERPROFILE APPDATA LOCALAPPDATA TEMP TMP WINDIR PROGRAMDATA PROGRAMFILES COMSPEC PATHEXT HOMEDRIVE HOMEPATH SYSTEMDRIVE COMPUTERNAME USERNAME NUMBER_OF_PROCESSORS PROCESSOR_ARCHITECTURE PROGRAMFILES(X86)'.split()}
    ENV.update(e,PYTHONNOUSERSITE='1',PYTHONDONTWRITEBYTECODE='1',DOCKER_HOST='npipe:////./pipe/docker_engine')
    os.environ.clear()
    os.environ.update(ENV)
    dc=['docker','compose','-p',e['COMPOSE_PROJECT_NAME'],'-f','compose.json']
    if action=='stop':return run(*dc,'stop')
    if action=='setup':
        need(not (ROOT/'.ready').exists(),'Already installed. Use START_LOCAL.bat')
        run(sys.executable,'-m','venv',ROOT/'.venv')
        run(PYTHON,'-m','pip','install','-r','requirements.txt','-c','pins.txt','waitress>=3.0.2,<4')
    else:need((ROOT/'.ready').is_file(),'Finish SETUP_LOCAL first')
    if action=='worker':
        return run(PYTHON,'-m','celery','-A','config.celery:app','worker','--pool=solo','--concurrency=1','--loglevel=INFO','--hostname=salocal@%h','-Q',NAME)
    run(*dc,'up','-d','--wait','--wait-timeout','120')
    manage=[PYTHON,'manage.py']
    run(*manage,'check')
    run(*manage,'shell','-c',"""from django.db import connection
from config.celery import app
from django.conf import settings
from redis import Redis
c=connection.cursor()
c.execute('select current_database(),current_user')
if c.fetchone()!=('smartarchive_local','smartarchive_local') or app.conf.broker_url!=settings.REDIS_URL or app.conf.task_default_queue!='smartarchive_local' or not Redis.from_url(settings.REDIS_URL).ping(): raise RuntimeError('Local isolation error')
print('LOCAL_SERVICES_OK')""")
    if action=='setup':
        run(*manage,'migrate','--noinput')
        run(*manage,'collectstatic','--noinput')
        (ROOT/'.ready').touch()
        print('LOCAL_INSTALLED. Create your local administrator account.',flush=True)
        return run(*manage,'createsuperuser')
    if action=='admin':return run(*manage,'createsuperuser')
    need(action=='start','Unknown action')
    from waitress import serve
    subprocess.Popen([str(PYTHON),'local.py','worker'],cwd=ROOT,env=ENV,creationflags=subprocess.CREATE_NEW_CONSOLE)
    from config.celery import app
    import socket
    node='salocal@'+socket.gethostname()
    for attempt in range(20):
        replies=app.control.inspect(destination=[node],timeout=1).active_queues() or {}
        if any(q['name']==NAME for q in replies.get(node,[])):
            print('LOCAL_WORKER_READY',flush=True)
            break
        time.sleep(1)
    else:raise RuntimeError('Worker not confirmed. Check worker window before restarting.')
    start_web()
def run_external(action):
    exe=sys.executable if action=='setup' else PYTHON
    raise SystemExit(subprocess.call([str(exe),'local.py',action],cwd=ROOT))
if __name__=='__main__':
    try:
        action=sys.argv[1]
        if HERE==ROOT:
            import msvcrt
            lock=open(ROOT/('.worker.lock' if action=='worker' else '.local.lock'),'a+b')
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        main(action)
    except Exception as ex:
        print('LOCAL_STOPPED',ex,flush=True)
        if sys.argv[1]=='worker':input('Press Enter')
        sys.exit(1)
