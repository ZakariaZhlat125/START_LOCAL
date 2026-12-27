"""Local stage-boundary resource policy. No OCR/barcode recognition settings changed."""
from __future__ import annotations
import ctypes
import hashlib
import json
import os
import platform
import shutil
import tempfile
import time
import statistics
from pathlib import Path
from dataclasses import dataclass, asdict

GIB = 1024**3
MODES = ('eco', 'balanced', 'performance', 'auto', 'custom')
LIMITS = {'barcode': 8, 'ocr': 8}
VERSION = 1
CONFIG = '.sa_resource_policy.json'

@dataclass(frozen=True)
class Hardware:
    logical_cpu: int
    total_bytes: int | None
    available_bytes: int | None
    cpu_percent: float | None
    disk_free_bytes: int | None
    fingerprint: str
    source: str


def _windows_sample():
    from ctypes import wintypes
    class MEMORY(ctypes.Structure):
        _fields_ = [('length', wintypes.DWORD), ('load', wintypes.DWORD)] + [(n, ctypes.c_ulonglong) for n in ('total','available','page_total','page_available','virtual_total','virtual_available','virtual_extended')]
    m=MEMORY(); m.length=ctypes.sizeof(m)
    kernel=ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GlobalMemoryStatusEx.argtypes=[ctypes.POINTER(MEMORY)]; kernel.GlobalMemoryStatusEx.restype=wintypes.BOOL
    kernel.GetSystemTimes.argtypes=[ctypes.POINTER(wintypes.FILETIME)]*3; kernel.GetSystemTimes.restype=wintypes.BOOL
    if not kernel.GlobalMemoryStatusEx(ctypes.byref(m)): raise OSError('GlobalMemoryStatusEx failed')
    def times():
        values=[wintypes.FILETIME() for _ in range(3)]
        if not kernel.GetSystemTimes(*(ctypes.byref(v) for v in values)): raise OSError('GetSystemTimes failed')
        return [(v.dwHighDateTime << 32) | v.dwLowDateTime for v in values]
    try:
        samples=[]
        a=times()
        for _ in range(3):
            time.sleep(.20); b=times(); idle,k,u=(y-x for x,y in zip(a,b)); total=k+u; a=b
            if total>0: samples.append(max(0.,min(100.,100*(total-idle)/total)))
        load=statistics.median(samples) if samples else None
    except OSError: load=None
    return int(m.total),int(m.available),load


def stable_identity(cpu, total):
    # Registry data is independent of the launcher environment and process bitness.
    if os.name == 'nt':
        import winreg
        def read(path, key):
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as h:
                return str(winreg.QueryValueEx(h, key)[0]).strip().lower()
        try:
            machine=read(r'SOFTWARE\Microsoft\Cryptography', 'MachineGuid')
            processor=read(r'HARDWARE\DESCRIPTION\System\CentralProcessor\0', 'ProcessorNameString')
            if not machine or not processor: return ''
            fields=['windows-registry-v2',machine,processor,cpu,total]
        except OSError:
            return ''  # fail closed: never trust imported calibration with unknown identity
    else:
        fields=['portable-v2',platform.node(),platform.machine(),platform.processor(),cpu,total]
    if total is None: return ''
    return hashlib.sha256(json.dumps(fields,ensure_ascii=True).encode()).hexdigest()


def snapshot(root: Path) -> Hardware:
    cpu=max(1,os.cpu_count() or 1); total=avail=load=None; source='unavailable'
    try:
        import psutil
        mem=psutil.virtual_memory(); total=int(mem.total); avail=int(mem.available)
        load=statistics.median(float(psutil.cpu_percent(interval=.2)) for _ in range(3)); source='psutil'
    except Exception:
        if os.name=='nt':
            try: total,avail,load=_windows_sample(); source='windows_native'
            except Exception: pass
    try: disk=shutil.disk_usage(root).free
    except OSError: disk=None
    fp=stable_identity(cpu,total)
    return Hardware(cpu,total,avail,load,disk,fp,source)


def load_policy(root: Path) -> dict:
    try:
        p=root/CONFIG
        if p.is_symlink() or not p.resolve().is_relative_to(root.resolve()) or p.stat().st_size>65536: return {}
        data=json.loads(p.read_text(encoding='utf-8'))
        return data if isinstance(data,dict) and data.get('version')==VERSION else {}
    except (OSError,ValueError,TypeError): return {}


def save_policy(root: Path, data: dict) -> None:
    path=root/CONFIG
    if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()): raise RuntimeError('Unsafe policy path')
    tmp=None
    try:
        with tempfile.NamedTemporaryFile(dir=root,prefix='.sa_policy_',delete=False,mode='w',encoding='utf-8') as f:
            tmp=Path(f.name); json.dump({'version':VERSION,**data},f,indent=2); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if tmp: tmp.unlink(missing_ok=True)


def _integer(value, default, max_value):
    return max(1,min(max_value,value)) if type(value) is int else default


def decide(stage: str, hw: Hardware, policy: dict, items: int, configured: int=2) -> dict:
    if stage not in LIMITS: raise ValueError('Unknown stage')
    limit=LIMITS[stage]; mode=policy.get('mode','auto')
    if mode not in MODES: mode='auto'
    profile=policy.get('calibration'); profile=profile if isinstance(profile,dict) else {}
    calibrated=bool(hw.fingerprint) and profile.get('fingerprint')==hw.fingerprint and profile.get('valid') is True and hw.total_bytes is not None
    nominal=_integer(profile.get(stage),2,limit) if calibrated else min(2,limit)
    if mode=='eco': nominal=1 if stage=='barcode' else min(2,nominal)
    elif mode=='balanced': nominal=min(nominal,2 if stage=='barcode' else 4)
    elif mode=='custom':
        custom=policy.get('custom'); custom=custom if isinstance(custom,dict) else {}
        nominal=_integer(custom.get(stage),_integer(configured,2,limit),limit)
    # A calibrated performance mode still obeys safety limits. Never changes recognition parameters.
    reasons=[]
    if not calibrated: reasons.append('uncalibrated_or_hardware_changed')
    if hw.available_bytes is None or hw.total_bytes is None:
        memory_cap=1; reasons.append('memory_telemetry_unavailable')
    else:
        reserve=max(int(1.5*GIB),int(hw.total_bytes*.10)); per_worker=int(GIB*(.75 if stage=='barcode' else 1.0))
        memory_cap=max(1,(hw.available_bytes-reserve)//per_worker)
        if hw.available_bytes<reserve+per_worker: reasons.append('low_memory_single_worker_warning')
        elif memory_cap<nominal: reasons.append('memory_budget')
    cpu_cap=max(1,hw.logical_cpu-1) if hw.logical_cpu>2 else max(1,hw.logical_cpu)
    if hw.cpu_percent is None:
        cpu_cap=min(cpu_cap,2); reasons.append('cpu_telemetry_unavailable')
    elif mode in ('custom','performance'):
        # The reading is a momentary one but the plan lasts for a whole stage.
        # Keep most of the chosen workers; the memory limit still applies in full.
        if hw.cpu_percent>=85:
            cpu_cap=min(cpu_cap,max(1,nominal*3//4)); reasons.append('reduced_for_cpu_load')
    elif hw.cpu_percent>=85:
        cpu_cap=1; reasons.append('high_cpu_load')
    elif hw.cpu_percent>=65:
        cpu_cap=min(cpu_cap,2); reasons.append('elevated_cpu_load')
    elif hw.cpu_percent>=40 and mode in ('auto','balanced','eco'):
        cpu_cap=min(cpu_cap,max(1,nominal//2)); reasons.append('moderate_cpu_load')
    workers=max(1,min(limit,nominal,memory_cap,cpu_cap,max(1,items)))
    return {'stage':stage,'mode':mode,'workers':workers,'nominal_workers':nominal,'calibrated':calibrated,'memory_cap':memory_cap,'cpu_cap':cpu_cap,'items':items,'reasons':reasons,'hardware':asdict(hw)}


def plan(root: Path, stage: str, items: int, configured: int=2) -> dict:
    return decide(stage,snapshot(root),load_policy(root),items,configured)


def merge_ocr_metrics(rows):
    """Summarize drained batches without losing fallback/cache information."""
    counts={k:sum(r[k] for r in rows) for k in ('ocr_process_results','ocr_sequential_results','ocr_parent_cache_results')}
    p=counts['ocr_process_results']; s=counts['ocr_sequential_results']; c=counts['ocr_parent_cache_results']
    backend='mixed' if p and s else ('process' if p else ('cache' if c and not s else 'sequential'))
    return {**counts,'ocr_execution_backend':backend,
            'ocr_document_workers':max((r['ocr_document_workers'] for r in rows),default=1),
            'ocr_configured_workers':max((r['ocr_configured_workers'] for r in rows),default=1),
            'ocr_peak_pending':max((r['ocr_peak_pending'] for r in rows),default=0),
            'ocr_fallback_reason':';'.join(sorted({r['ocr_fallback_reason'] for r in rows if r['ocr_fallback_reason']}))}
