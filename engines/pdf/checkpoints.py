"""Private, versioned evidence checkpoints. Never publish or resume jobs here."""
from __future__ import annotations
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile

logger = logging.getLogger(__name__)
REVISION = 1


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def engine_revision(root):
    # Bind checkpoint evidence to the actual engine implementation, not worker count.
    h = hashlib.sha256()
    for path in sorted(Path(root).rglob('*.py')):
        if '__pycache__' not in path.parts:
            h.update(str(path.relative_to(root)).replace('\\', '/').encode())
            h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


class EvidenceStore:
    def __init__(self, private_root, upload_id, identity):
        self.identity = {'revision': REVISION, **identity, 'upload_id': str(upload_id)}
        self.key = digest(self.identity)
        root = Path(private_root).resolve()
        self.root = root / 'checkpoints_v5a' / str(int(upload_id)) / self.key
        if not self.root.resolve().is_relative_to(root):
            raise ValueError('Unsafe checkpoint directory')

    def _path(self, name):
        if not name or not all(c.isascii() and (c.isalnum() or c in '-_') for c in name):
            raise ValueError('Invalid checkpoint name')
        path = self.root / (name + '.json')
        if path.is_symlink() or not path.resolve().is_relative_to(self.root.resolve()):
            raise ValueError('Unsafe checkpoint file')
        return path

    def read(self, name):
        try:
            path = self._path(name)
            with path.open('rb') as f:
                obj = json.load(f)
            body = obj['body']
            if obj['sha256'] != digest(body) or body['key'] != self.key or body['name'] != name:
                return None
            return body['payload']
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return None

    def write(self, name, payload):
        temp = None
        try:
            path = self._path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            body = {'key': self.key, 'name': name, 'payload': payload}
            data = canonical({'body': body, 'sha256': digest(body)})
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.pending-', delete=False) as f:
                temp = Path(f.name)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, path)
            return True
        except (OSError, ValueError, TypeError):
            logger.warning('CHECKPOINT_WRITE_FAILED name=%s', name, exc_info=True)
            return False
        finally:
            if temp is not None:
                try: temp.unlink(missing_ok=True)
                except OSError: pass


def scan_with_checkpoint(store, name, indexes, scan, progress, metrics, interval=20):
    """scan(missing_indexes, progress, page_result) returns a complete map for missing indexes."""
    expected = set(indexes)
    name = name + '-' + digest(sorted(expected))
    raw = store.read(name) if store else None
    saved = {}
    if isinstance(raw, dict):
        try:
            for key, values in raw.items():
                i = int(key)
                if str(i) != key or i not in expected or not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                    raise ValueError('Invalid page evidence')
                saved[i] = values
        except (ValueError, TypeError):
            saved = {}
    reused = len(saved)
    metrics['barcode_pages_reused'] = metrics.get('barcode_pages_reused', 0) + reused
    missing = sorted(expected - set(saved))
    since_save = 0
    def received(i, values):
        nonlocal since_save
        if i not in expected:
            raise ValueError('Unexpected barcode page')
        saved[i] = values
        since_save += 1
        if store and since_save >= interval:
            store.write(name, {str(k): v for k, v in saved.items()})
            since_save = 0
    def report(done, total):
        if progress: progress(reused + done, len(expected))
    if reused and progress: progress(reused, len(expected))
    if missing:
        result = scan(missing, report, received)
        if set(result) != set(missing):
            raise ValueError('Incomplete barcode scan result')
        saved.update(result)
    if set(saved) != expected:
        raise ValueError('Incomplete checkpoint coverage')
    if store: store.write(name, {str(k): v for k, v in saved.items()})
    return saved


def assert_split_manifest(store, manifest):
    """Reject drift on retry; never use unverified old boundaries to split a PDF."""
    if store is None:
        return False
    name = 'split-manifest'
    prior = store.read(name)
    if prior is not None:
        if prior != manifest:
            raise RuntimeError('SPLIT_MANIFEST_MISMATCH: retry boundaries differ; inspect evidence before proceeding')
        return True
    if store._path(name).exists():
        raise RuntimeError('SPLIT_MANIFEST_INVALID: existing manifest cannot be verified')
    if not store.write(name, manifest):
        raise RuntimeError('SPLIT_MANIFEST_WRITE_FAILED: cannot guarantee retry consistency')
    return False
