from pathlib import Path
from hashlib import sha256
from datetime import datetime,timezone
import zipfile,json,os,re,stat,tempfile
ROOTS={'apps','config','engines','templates','static','locale','tests','frontend','nextgen','web','ui','requirements'}
SKIP={'node_modules','__pycache__','media','private_media','uploads','logs','coverage','backups','reports','cache','secrets','fixtures','venv'}
SUFFIX={'.py','.html','.css','.scss','.js','.mjs','.cjs','.ts','.tsx','.jsx','.svg','.woff','.woff2','.ttf','.po','.mo','.ico','.png','.webp'}
BASE={'manage.py','pyproject.toml','poetry.lock','uv.lock','requirements.txt','requirements-dev.txt','requirements-prod.txt','package.json','package-lock.json','tsconfig.json','vite.config.ts','vite.config.js'}
def allowed(rel):
    parts=Path(rel).parts
    if not parts or rel.is_absolute() or any(x.startswith('.') or x.lower() in SKIP for x in parts):return False
    if len(parts)==1:return rel.name in BASE
    if parts[0] not in ROOTS:return False
    if re.search(r'(^|[._-])(secret[s]?|credentials|private[_-]key|local_settings|settings_local|password)([._-]|$)',rel.name,re.I):return False
    return rel.name in BASE or rel.suffix.lower() in SUFFIX or (parts[0]=='requirements' and rel.suffix=='.txt')
def linked(p):
    return p.is_symlink() or bool(getattr(p.lstat(),'st_file_attributes',0)&stat.FILE_ATTRIBUTE_REPARSE_POINT)
def files(root):
    root=Path(root).resolve(strict=True)
    def fail(error):raise error
    for folder,dirs,names in os.walk(root,onerror=fail):
        parent=Path(folder)
        dirs[:]=sorted(d for d in dirs if not d.startswith('.') and d.lower() not in SKIP and (parent!=root or d in ROOTS) and not linked(parent/d))
        for n in sorted(names):
            p=parent/n
            if allowed(p.relative_to(root)) and not linked(p) and p.is_file() and p.resolve().is_relative_to(root):yield p
def digest(data):return sha256(data).hexdigest()
def verify(path,manifest):
    with zipfile.ZipFile(path) as z:
        if sorted(z.namelist())!=sorted([*manifest,'MANIFEST.json']):raise ValueError('File list differs')
        if json.loads(z.read('MANIFEST.json'))['files']!=manifest:raise ValueError('Manifest mismatch')
        for n,h in manifest.items():
            if digest(z.read(n))!=h:raise ValueError('ZIP content mismatch')
def build(root,dest,reference,versions):
    root=root.resolve()
    if dest.resolve().is_relative_to(root):raise ValueError('Extract P7A outside DEV')
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    path=dest/('SmartArchive_SOURCE_ONLY_'+stamp+'.zip')
    manifest={}
    with tempfile.TemporaryDirectory(dir=dest) as folder:
        tmp=Path(folder)/'snapshot.zip'
        with zipfile.ZipFile(tmp,'w',zipfile.ZIP_DEFLATED) as z:
            for p in files(root):
                rel=p.relative_to(root).as_posix()
                if p.stat().st_size>64000000:raise ValueError('Oversized source asset')
                data=p.read_bytes()
                if p.suffix=='.py':compile(data,rel,'exec')
                manifest[rel]=digest(data)
                z.writestr(rel,data)
            if 'manage.py' not in manifest or any(manifest.get(n)!=h for n,h in reference.items()):raise ValueError('Required source missing or changed')
            z.writestr('MANIFEST.json',json.dumps(dict(files=manifest,versions=versions,scope='selected_dev_source_only',production_authorized=False),indent=2))
        verify(tmp,manifest)
        if {p.relative_to(root).as_posix():digest(p.read_bytes()) for p in files(root)}!=manifest:raise ValueError('Source changed during capture')
        os.rename(tmp,path)
    return dict(filename=path.name,files=len(manifest),verified=True,bytes=path.stat().st_size,sha256=digest(path.read_bytes()),groups=sorted({n.split('/')[0] for n in manifest if '/' in n}))
