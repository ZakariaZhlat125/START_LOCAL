"""Non-destructive PDF page revisions; independent of Django."""
from pathlib import PurePosixPath
import hashlib
import re
import uuid
import pymupdf as fitz

MAX_PAGES = 2000
ROTATIONS = {0, 90, 180, 270}

def revision_page_count(name, upload_id, document_id):
    """An immutable revision name encodes its validated output page count.
    The source range is intentionally not changed.
    """
    prefix = f"uploads/{upload_id}/e/{str(document_id).replace('-', '')[:16]}-"
    match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]{0,3})-[a-f0-9]{16}\.pdf", str(name))
    if match and int(match[1]) <= MAX_PAGES:
        return int(match[1])
    return None

def revision_name(upload_id, document_id, count):
    if not 1 <= count <= MAX_PAGES:
        raise ValueError("Invalid page count")
    name = f"uploads/{upload_id}/e/{str(document_id).replace('-', '')[:16]}-{count}-{uuid.uuid4().hex[:16]}.pdf"
    if len(name) > 100:
        raise ValueError("Revision name too long")
    return name

def validate_plan(raw, count):
    if type(raw) is not list or not 1 <= len(raw) <= count <= MAX_PAGES:
        raise ValueError("Keep at least one page")
    seen = set()
    plan = []
    for item in raw:
        if type(item) is not dict or set(item) != {"page", "rotation"}:
            raise ValueError("Invalid page action")
        p, r = item["page"], item["rotation"]
        if type(p) is not int or type(r) is not int or p not in range(1, count+1) or p in seen or r not in ROTATIONS:
            raise ValueError("Invalid page or rotation")
        seen.add(p)
        plan.append((p, r))
    if plan == [(p, 0) for p in range(1, count+1)]:
        raise ValueError("No changes")
    return plan

def open_pdf(path):
    doc = fitz.open(str(path))
    if not doc.is_pdf or doc.needs_pass or not 1 <= doc.page_count <= MAX_PAGES:
        doc.close()
        raise ValueError("Unsupported, encrypted, empty or oversized PDF")
    return doc

def make_revision(source, destination, raw):
    """Copy original page content, do not rasterize or overwrite source."""
    if source.resolve() == destination.resolve() or destination.exists():
        raise ValueError("Unsafe destination")
    with open_pdf(source) as pdf:
        count = pdf.page_count
        plan = validate_plan(raw, count)
        rotations = [(pdf[p-1].rotation + r) % 360 for p, r in plan]
        pdf.select([p-1 for p, _ in plan])
        for idx, rotation in enumerate(rotations):
            pdf[idx].set_rotation(rotation)
        pdf.save(str(destination), garbage=3, deflate=True)
    with open_pdf(destination) as check:
        if check.page_count != len(plan) or [p.rotation for p in check] != rotations:
            raise ValueError("Revision validation failed")
    return count, plan

def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as src:
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def preview_png(path, page, rotation):
    if rotation not in ROTATIONS:
        raise ValueError("Invalid rotation")
    with open_pdf(path) as pdf:
        if not 1 <= page <= pdf.page_count:
            raise ValueError("Invalid page")
        p = pdf[page-1]
        rect = p.rect
        scale = min(1.9, 1600/max(rect.width,rect.height,1))
        pix = p.get_pixmap(matrix=fitz.Matrix(scale,scale).prerotate(rotation), alpha=False)
        return pix.tobytes("png")
