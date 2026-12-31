from __future__ import annotations

from dataclasses import dataclass, replace
from contextvars import ContextVar
import math
import logging
import re
import statistics

from django.conf import settings
from PIL import Image, ImageOps

from engines.naming.classification import classify_document_type
from engines.naming.decision import CandidateEvidence, decide_document_number
from engines.naming.extraction import extract_number_candidates, select_primary_candidates
from engines.naming.normalization import normalize_number, normalize_arabic_text
from engines.naming.extraction import looks_like_vat_registration
from engines.ocr.invoice_cells import boxed_number, faint_serial
from engines.ocr.tesseract import OCRAttempt, recognize_image
from engines.pdf.renderer import render_page_image

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RecognitionBundle:
    pdf_text: str
    attempts: tuple[OCRAttempt, ...]
    candidates: tuple[dict, ...]
    document_type: str = "unknown"
    type_confidence: float = 0.0
    stopped_early: bool = False
    stop_reason: str = ""
    label_focus_attempted: bool = False
    label_focus_confirmed: bool = False
    page_number: int = 1


def _confidence_token(token):
    # Only strip exterior punctuation and invisible direction controls. Never
    # concatenate digits from separate OCR words or inherit a label's score.
    clean = re.sub(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", str(token))
    clean=clean.strip(" \t[](){}|:;,.‘’“”\"'")
    return "" if re.search(r"\s",clean) else normalize_number(clean)


def _word_row_overlap(a, b):
    return min(a[3], b[3]) - max(a[1], b[1]) >= 0.45 * min(a[3]-a[1], b[3]-b[1])


def _serial_anchor_box(attempt, candidate, size):
    # Verify that the exact digit token is physically beside both words of a
    # serial label, not merely nearby in Tesseract's flattened reading order.
    width, height = size
    value = candidate["value"]
    line = candidate.get("line_box")
    if not line or not re.fullmatch(r"[0-9]{8,32}", value) or looks_like_vat_registration(value):
        return None
    tokens = [(text, conf, box) for text, conf, box in attempt.word_boxes
              if 0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height]
    hits = [box for text, conf, box in tokens if _confidence_token(text) == value
            and line[0] <= box[0] <= box[2] <= line[2]
            and line[1] <= box[1] <= box[3] <= line[3]]
    if len(hits) != 1:
        return None
    box = hits[0]
    # A crop spanning a substantial part of the page is not a digit token.
    if box[2]-box[0] > 0.45*width or box[3]-box[1] > 0.08*height:
        return None
    for side in (-1, 1):
        neighbours = []
        for text, _, other in tokens:
            if not _word_row_overlap(box, other):
                continue
            gap = box[0]-other[2] if side == -1 else other[0]-box[2]
            if 0 <= gap <= min(0.22*width, 4.0*(box[2]-box[0])):
                neighbours.append((gap, text))
        # Read nearby tokens nearest-first, stop at another numeric field.
        near = []
        for _, word in sorted(neighbours):
            normalized = normalize_arabic_text(word).casefold()
            if re.search(r"[0-9]{4,}", normalized):
                break
            near.append(normalized)
            if len(near) >= 8:
                break
        joined = " ".join(near)
        english = bool(re.search(r"(?:invoice|imvoice|invoce)", joined) and re.search(r"serial", joined))
        arabic = bool(re.search(r"تسلسل", joined) and re.search(r"(?:الفاتوره|الفاتورة|الفتوره|الفقوره)", joined))
        if english or arabic:
            # Don't allow a different field label between the token and serial.
            if re.search(r"(?:tax\s*code|tax\s*number|commercial\s*registration|الرقم\s*الضريبي|السجل\s*التجاري)", joined):
                continue
            return box
    return None


def _serial_crop(image, box, anchor_size):
    w, h = image.size
    aw, ah = anchor_size
    if abs((w/h)/(aw/ah)-1) > 0.015:
        return None
    x0,y0,x1,y1 = (box[0]*w/aw,box[1]*h/ah,box[2]*w/aw,box[3]*h/ah)
    # Keep the field isolated: never include neighbouring numbers or labels.
    px=max(1, (x1-x0)*0.025)
    py=max(2, (y1-y0)*0.20)
    crop=image.crop((max(0, math.floor(x0-px)), max(0, math.floor(y0-py)),
                     min(w, math.ceil(x1+px)), min(h, math.ceil(y1+py))))
    if crop.width < 24 or crop.height < 8:
        return None
    scale=min(4.0, max(1.0, 80/crop.height))
    crop=ImageOps.grayscale(crop).resize((round(crop.width*scale),round(crop.height*scale)),Image.Resampling.LANCZOS)
    # Faint table rules above/below the numeral can make PSM 7 see an empty
    # line. Trim only the quiet vertical margins around one dominant ink band,
    # not an arbitrary percentage or any pixels within the numeral band.
    pixels=crop.load()
    ink=[sum(pixels[x,y]<150 for x in range(crop.width)) for y in range(crop.height)]
    active=[y for y,n in enumerate(ink) if n>=max(3,crop.width*0.02)]
    if active:
        lo,hi=min(active),max(active)+1
        outside=sum(ink[:lo])+sum(ink[hi:])
        if (hi-lo>=0.22*crop.height and lo<=crop.height*0.5<=hi
            and outside<=0.10*max(1,sum(ink))):
            crop=crop.crop((0,max(0,lo-3),crop.width,min(crop.height,hi+3)))
    # Normalize the isolated band to a useful glyph height, without reducing
    # higher-resolution text and without unlimited upsampling.
    ratio=min(3.0,max(1.0,64/crop.height))
    if ratio>1:
        crop=crop.resize((round(crop.width*ratio),round(crop.height*ratio)),Image.Resampling.LANCZOS)
    return ImageOps.expand(crop, border=24, fill=255)


def _serial_field_attempts(candidates, attempts, images, doc_type, strong_confidence):
    # Only an already strong, labelled, full-page invoice serial can nominate
    # a region. The expected digits are never supplied to Tesseract.
    if doc_type not in {"tax_invoice", "sales_invoice", "purchase_invoice", "invoice"}:
        return [], []
    primary = select_primary_candidates(candidates, doc_type)
    strong = [c for c in primary if c["source"] == "pdf_text" or (
              c.get("confidence") is not None and c["confidence"] >= strong_confidence)]
    if len({c["value"] for c in strong}) != 1:
        return [], []
    by_key = {f"tesseract:{a.dpi}:{a.psm}:{a.profile}": a for a in attempts
              if a.profile not in {"label_focus", "serial_field_focus"}}
    options=[]
    for item in strong:
        attempt=by_key.get(item["run_key"])
        if item["field_key"] != "invoice_serial" or attempt is None or attempt.dpi not in images:
            continue
        size=images[attempt.dpi].size
        box=_serial_anchor_box(attempt,item,size)
        if box:
            options.append((item["confidence"],attempt.dpi,item,box,size))
    if not options:
        return [], []
    _, _, anchor, box, size=max(options,key=lambda option:(option[0],option[1]))
    # Actual distinct page raster sizes, not two calls on the same pixels.
    chosen=[]
    used_sizes=set()
    for dpi in sorted(images,reverse=True):
        if images[dpi].size not in used_sizes:
            chosen.append(dpi)
            used_sizes.add(images[dpi].size)
        if len(chosen)==2:
            break
    if len(chosen)!=2:
        return [], []
    output=[]
    evidence=[]
    for dpi in chosen:
        crop=_serial_crop(images[dpi],box,size)
        if crop is None:
            continue
        # Do not use a digit whitelist: an unexpected OCR letter is a reason
        # for review, not a character to silently coerce into a digit.
        read=recognize_image(crop,dpi=dpi,psm=7,profile="serial_field_focus")
        output.append(read)
        isolated=_isolated_word(read)
        if isolated is None:
            continue
        value,score=isolated
        evidence.append({"source":"tesseract","run_key":f"tesseract:{dpi}:7:serial_field_focus",
                         "value":value,"display_value":value,"label":anchor["label"],
                         "context":"Serial field crop: "+read.text,"confidence":score,
                         "field_key":"invoice_serial","priority":anchor["priority"],"line_box":None})
    return output,evidence


# P3C: a bounded, label-anchored invoice header rescue. These crops are
# additional evidence, never full-page attempts, and cannot override a
# previously accepted decision or a genuine strong/repeated conflict.
_REGION_PROFILE = "invoice_roi_focus"
_HEADER_PROFILE = "invoice_roi_header"
_INVOICE_TYPES = {"tax_invoice", "invoice", "purchase_invoice", "sales_invoice"}


def _label_word(text):
    text = normalize_arabic_text(str(text)).casefold()
    return re.sub(r"[^a-z0-9\u0621-\u064a]", "", text)


def _layout_anchors(attempt, size):
    """Find a complete semantic label at a physically plausible same-row location.

    The field is left of the label in the supported bilingual/RTL invoice layout.
    Both label words must be observed; no company name, serial format, fixed
    coordinates or expected number are used.
    """
    w, h = size
    words = [
        (_label_word(text), score, tuple(box))
        for text, score, box in attempt.word_boxes
        if 0 <= box[0] < box[2] <= w and 0 <= box[1] < box[3] <= h
        and box[1] < h*.42 and len(str(text)) <= 32
    ]
    matches = []
    ar_invoice = {"الفاتوره", "الفاتورة", "الفتوره", "الفقوره"}
    for a, ac, ab in words:
        for b, bc, bb in words:
            field = kind = None
            # English reads left to right; Arabic label words right to left.
            if re.fullmatch(r"[est]?invoice|imvoice|invoce", a) and b == "serial" and ab[0] < bb[0]:
                field, kind = "invoice_serial", "en"
                left, right = ab, bb
            elif a == "تسلسل" and b in ar_invoice and bb[0] < ab[0]:
                field, kind = "invoice_serial", "ar"
                left, right = bb, ab
            elif a == "رقم" and b in {"الفاتوره", "الفاتورة"} and bb[0] < ab[0]:
                field, kind = "invoice_number", "ar"
                left, right = bb, ab
            else:
                continue
            hh = max(ab[3]-ab[1], bb[3]-bb[1])
            gap = right[0]-left[2]
            # OCR may return one malformed oversized word box; do not let that
            # supply geometry for a different row or a distant field.
            if not (_word_row_overlap(ab, bb) and -.5*hh <= gap <= 1.6*hh
                    and hh < .04*h and max(ab[2]-ab[0], bb[2]-bb[0]) <= .09*w):
                continue
            scores = [float(s) for s in (ac,bc) if s is not None and math.isfinite(float(s))]
            if not scores or max(scores)<80:
                continue
            x0=min(ab[0],bb[0]); x1=max(ab[2],bb[2])
            y0=min(ab[1],bb[1]); y1=max(ab[3],bb[3])
            if field == "invoice_number":
                # Explicitly reject supplier/customer reference labels near the
                # Arabic invoice-number phrase. A different semantic field is
                # not permitted to donate a number.
                for word,_,other in words:
                    if word in {"المورد","العميل","مرجع","المور","الضريبي"} and _word_row_overlap((x0,y0,x1,y1),other):
                        dx=max(x0-other[2],other[0]-x1,0)
                        if dx<=1.4*hh:
                            break
                else:
                    matches.append((field,kind,x0/w,(y0+y1)/2/h,hh/h,
                                    attempt.dpi,min(scores) if len(scores)==2 else -1,
                                    (x0,y0,x1,y1), attempt))
                continue
            matches.append((field,kind,x0/w,(y0+y1)/2/h,hh/h,
                            attempt.dpi,min(scores) if len(scores)==2 else -1,
                            (x0,y0,x1,y1), attempt))
    return matches


def _confirmed_anchor(anchors):
    """Require the same label on at least two genuine independent DPI images."""
    groups=[]
    for a in anchors:
        near=[b for b in anchors if a[:2]==b[:2] and
              abs(a[2]-b[2])<=.022 and abs(a[3]-b[3])<=.009]
        if len({b[5] for b in near})>=2 and any(b[6]>=50 for b in near):
            groups.append(near)
    if not groups:
        return None
    fields={g[0][0] for g in groups}
    if len(fields)!=1:
        return None
    # Bilingual labels may identify one field twice. The English label is
    # generally closest to the value in this layout. Require same row; two
    # genuinely distinct serial labels remain ambiguous.
    chosen=[g for g in groups if g[0][1]=="en"] or groups
    best=max(chosen,key=lambda g:(len({b[5] for b in g}),len(g)))
    x,y=statistics.median(b[2] for b in best),statistics.median(b[3] for b in best)
    for g in groups:
        if abs(statistics.median(b[3] for b in g)-y)>.009:
            return None
        if g[0][1]==best[0][1] and abs(statistics.median(b[2] for b in g)-x)>.022:
            return None
    # One vote per actual DPI, using best label evidence.
    by_dpi={}
    for b in best:
        if b[5] not in by_dpi or b[6]>by_dpi[b[5]][6]:
            by_dpi[b[5]]=b
    selected=list(by_dpi.values())
    x=statistics.median(b[2] for b in selected)
    y=statistics.median(b[3] for b in selected)
    hh=statistics.median(b[4] for b in selected)
    return best[0][0], x, y, hh, selected


def _runs(indices,gap):
    groups=[]
    for n in indices:
        if not groups or n-groups[-1][-1]>gap:
            groups.append([n])
        else:
            groups[-1].append(n)
    return [(g[0],g[-1]+1) for g in groups]


def _red_field_crop(image,x,y,h,*,faint=False):
    """Isolate red ink in the same-row value zone, rejecting alternative bands.

    The color mask locates the glyphs; a substantial secondary line or group
    makes the region ambiguous. Never select numbers using a desired value.
    """
    w,ht=image.size
    x1=round(x*w);yc=round(y*ht);dy=max(5,round(h*ht*1.2))
    x0=max(0,x1-round(w*.19));y0=max(0,yc-dy);y1=min(ht,yc+dy)
    if x1-x0<20 or y1-y0<8:
        return None
    roi=image.crop((x0,y0,x1,y1)).convert("RGB")
    rw,rh=roi.size
    # Pure Pillow/Python; no new numerical or native dependency.
    mask=[]; gray=[]
    pix=roi.load()
    for iy in range(rh):
        row=[]; levels=[]
        for ix in range(rw):
            r,g,b=pix[ix,iy]
            colored=(r-max(g,b)>=(8 if faint else 12) and max(g,b)<(238 if faint else 225))
            row.append(int(colored))
            levels.append(int(min(g,b)*.8) if colored else 255)
        mask.append(row);gray.extend(levels)
    row_mass=[sum(row) for row in mask]
    bands=_runs((i for i,n in enumerate(row_mass) if n>=max(2,rw*.009)),2)
    if not bands:
        return None
    ys,ye=max(bands,key=lambda v:(v[1]-v[0],sum(row_mass[v[0]:v[1]])))
    if ye-ys<4 or any(e-s>=.70*(ye-ys) for s,e in bands if (s,e)!=(ys,ye)):
        return None
    ymin=max(0,ys-1);ymax=min(rh,ye+1)
    col_mass=[sum(mask[i][j] for i in range(ymin,ymax)) for j in range(rw)]
    cols=_runs((i for i,n in enumerate(col_mass) if n>=max(1,(ye-ys)*.08)),max(2,round((ye-ys)*.7)))
    if not cols:
        return None
    xs,xe=max(cols,key=lambda v:sum(col_mass[v[0]:v[1]]))
    mass=sum(col_mass[xs:xe])
    for cs,ce in cols:
        if (cs,ce)==(xs,xe):
            continue
        other_mass=sum(col_mass[cs:ce])
        other_rows=[iy for iy in range(ymin,ymax) if any(mask[iy][cs:ce])]
        # A separately spaced digit is not table noise. Reject it even if its
        # ink mass is much smaller than the long main string.
        if other_mass>.18*mass or (other_rows and other_mass>=max(4,.015*mass)
                and max(other_rows)-min(other_rows)+1>=.55*(ye-ys)):
            return None
    xmin=max(0,xs-1);xmax=min(rw,xe+1)
    bw,bh=xmax-xmin,ymax-ymin
    if not (.025*w<=bw<=.17*w and 4<=bh<=dy*1.6 and bw/bh>=3):
        return None
    if xs<=0 or xe>=rw or ys<=0 or ye>=rh:
        return None   # a clipped digit band cannot prove an identifier
    processed=Image.new("L",(rw,rh))
    processed.putdata(gray)
    crop=processed.crop((xmin,ymin,xmax,ymax))
    scale=max(1,min(5,48/crop.height))
    crop=crop.resize((round(crop.width*scale),round(crop.height*scale)),Image.Resampling.LANCZOS)
    box=((x0+xmin)/w,(y0+ymin)/ht,(x0+xmax)/w,(y0+ymax)/ht)
    if not 0 <= x-box[2] <= max(.065,7*h):
        return None  # do not reach into a remote table column
    return ImageOps.expand(crop,border=24,fill=255),box


def _adjacent_black_token(anchor,size,support):
    """A short black number is usable only beside the exact Arabic label."""
    field,kind,_,_,_,_,_,label,attempt=anchor
    if kind!="ar":
        return None
    w,h=size
    hh=label[3]-label[1]
    possible=[]
    for text,score,box in attempt.word_boxes:
        value=_confidence_token(text)
        gap=label[0]-box[2]
        if not (re.fullmatch(r"[0-9]{1,32}",value) and value.strip("0")
                and score is not None and math.isfinite(float(score)) and score>=support
                and 0<=gap<=max(3.5*hh,.035*w) and _word_row_overlap(label,box)
                and not looks_like_vat_registration(value)):
            continue
        # Never jump across another word/field to reach a number.
        intervening=[_label_word(t) for t,_,b in attempt.word_boxes
                     if b[0]>=box[2] and b[2]<=label[0] and _word_row_overlap(label,b)]
        if any(t for t in intervening):
            continue
        possible.append((value,tuple(box)))
    if len(possible)!=1:
        return None
    value,b=possible[0]
    return value,(b[0]/w,b[1]/h,b[2]/w,b[3]/h)


def _same_region(a,b):
    # Same physical field on separate rasters. Small OCR glyph/border
    # variations are allowed, but a different cell/row is not.
    return all(abs(x-y)<=tol for x,y,tol in zip(a,b,(.022,.009,.022,.009)))


def _isolated_word(attempt):
    # Pure vertical box artifacts are not a second number. Reject any text,
    # second digit token or letters, even if its confidence is low.
    words=[(word,score) for line in attempt.line_word_confidences for word,score in line]
    if attempt.error:
        return None
    words=[(w,s) for w,s in words if not re.fullmatch(r"[|\[\]{}()⎮│]+",str(w).strip())]
    if len(words)!=1:
        return None
    value=_confidence_token(words[0][0]);score=words[0][1]
    if not re.fullmatch(r"[0-9]{1,32}",value) or not value.strip("0") or looks_like_vat_registration(value):
        return None
    return value,score


# Enabled only by the read-only verifier. No cross-document global history.
region_trace = ContextVar("region_trace", default=None)

def _note(stage, **details):
    trace = region_trace.get()
    if trace is not None:
        trace.append(dict(stage=stage, **details))


def _english_serial_labels(images, dpis, output, anchors):
    """Read printed English labels separately from Arabic. Never infer a
    serial from a colour, a supplier template or a numeric pattern alone."""
    for dpi in dpis:
        im=images[dpi]
        head=im.crop((0,0,im.width,round(im.height*.36)))
        a=recognize_image(head,dpi=dpi,psm=11,profile="invoice_label_en")
        output.append(a)
        anchors.extend(_layout_anchors(a,im.size))
        # Re-read a single label when a colon or table border fused with
        # Invoice. Serial alone is never sufficient to identify the field.
        tokens=[box for t,c,box in a.word_boxes if _label_word(t)=="serial"
                and c is not None and c>=80]
        if len(tokens)!=1:
            continue
        l,t,r,b=tokens[0]
        h=b-t
        if not 4<=h<=.035*im.height or not 1.5*h<=r-l<=6*h:
            continue
        x=max(0,l-round(1.65*(r-l)))
        y=max(0,t-round(.6*h))
        strip=im.crop((x,y,min(im.width,r+round(.25*h)),min(im.height,b+round(.6*h))))
        line=recognize_image(strip,dpi=dpi,psm=7,profile="invoice_label_en")
        output.append(line)
        boxes=tuple((word,score,(u+x,v+y,w+x,z+y)) for word,score,(u,v,w,z) in line.word_boxes)
        anchors.extend(_layout_anchors(replace(line,word_boxes=boxes),im.size))
    _note("english_label_pass", anchors=len(anchors))


def _word_position(item, attempts, images):
    """Match a candidate to exactly one original word on its OCR line."""
    line=item.get("line_box")
    if item.get("source")!="tesseract" or not line:
        return None
    matches=[a for a in attempts if a.profile in {"balanced","sharp","clean"}
             and a.dpi in images and not a.error
             and item["run_key"]==f"tesseract:{a.dpi}:{a.psm}:{a.profile}"]
    if len(matches)!=1:
        return None
    a=matches[0]
    w,h=images[a.dpi].size
    hits=[b for t,c,b in a.word_boxes if _confidence_token(t)==item["value"]
          and c is not None and c==item.get("confidence")
          and 0<=line[0]<=b[0]<b[2]<=line[2]<=w
          and 0<=line[1]<=b[1]<b[3]<=line[3]<=h]
    if len(hits)!=1:
        return None
    l,t,r,b=hits[0]
    return (l/w,t/h,r/w,b/h)


def _spatial_review(candidates, evidence, boxes, attempts, images, family, strong, support, runs, dpis):
    # Only discard an isolated stray digit with positive geometric proof.
    # Do not use number length or a strong crop by itself to resolve a conflict.
    if len(evidence)!=3 or len(boxes)!=3 or len({e["value"] for e in evidence})!=1:
        return
    value=evidence[0]["value"]
    if len(value)<8 or any(e.get("confidence") is None or not max(80,strong)<=e["confidence"]<=100
                           for e in evidence):
        return
    primary=select_primary_candidates(candidates,family)
    positions=[(c,_word_position(c,attempts,images)) for c in primary]
    for c,pos in positions:
        _note("candidate_position", value=c["value"], run=c["run_key"], box=pos)
    if not any(c["value"]==value and pos and _same_region(pos,boxes[0])
               and max(80,strong)<=c["confidence"]<=100 for c,pos in positions):
        _note("no_full_page_spatial_match")
        return
    single=[(c,pos) for c,pos in positions if re.fullmatch("[0-9]",c["value"])]
    if len(single)!=1:
        return
    rival,pos=single[0]
    if pos is None or not all(pos[3]+.012<b[1] or pos[1]>b[3]+.012 for b in boxes):
        _note("rival_unlocated_or_same_row")
        return
    # A separate labelled invoice row is a real conflict even if distant.
    for a in attempts:
        if a.dpi in images and a.profile in {"balanced","sharp","clean",_HEADER_PROFILE}:
            if any(abs(anchor[3]-(pos[1]+pos[3])/2)<.016
                   for anchor in _layout_anchors(a,images[a.dpi].size)):
                _note("rival_label_nearby")
                return
    kept=[c for c in candidates if c is not rival]
    if len(kept)!=len(candidates)-1:
        return
    decision=_current_decision(kept+evidence,family,runs,strong,support,dpis)
    if decision.accepted and decision.value==value:
        _note("separate_row_digit_excluded", value=rival["value"], run=rival["run_key"])
        candidates[:]=kept


def _bounded_cell(im,box):
    """Find four printed rules around a labelled serial on the original image."""
    w,h=im.size
    x,y,u,v=[round(a*b) for a,b in zip(box,(w,h,w,h))]
    m=v-y
    if not (8<=m<=.035*h and 3*m<=u-x<=.18*w and
            x>=4*m and u+4*m<w and y>=2*m and v+2*m<h):
        return None
    gray=im.crop((x-4*m,y-2*m,u+4*m,v+2*m)).convert("L")
    px=gray.load()
    def dark(i,j):
        return px[i-x+4*m,j-y+2*m]<205
    def vertical(indices):
        return next((i for i in indices if sum(dark(i,j) for j in range(y,v))>.8*m),None)
    def horizontal(indices):
        return next((j for j in indices if sum(dark(i,j) for i in range(x,u))>.8*(u-x)),None)
    l=vertical(range(x-2,x-4*m,-1))
    r=vertical(range(u+2,u+4*m))
    t=horizontal(range(y-1,y-2*m,-1))
    b=horizontal(range(v+1,v+2*m))
    if None in (l,t,r,b):
        return None
    pad=max(2,round(.15*m))
    if min(x-l,r-u,y-t,b-v)<=pad or min(x-l,r-u)<m:
        return None
    if any(sum(any(dark(i+k,j) for k in (-1,0,1)) for j in range(t,b))<.75*(b-t)
           for i in (l,r)):
        return None
    if any(sum(any(dark(i,j+k) for k in (-1,0,1)) for i in range(l,r))<.75*(r-l)
           for j in (t,b)):
        return None
    # An extra glyph of any colour in either margin vetoes the rescue.
    for i in (*range(l+pad,x-1),*range(u+1,r-pad+1)):
        if sum(dark(i,j) for j in range(t+pad,b-pad+1))>=max(2,m*.15):
            return None
    cell=im.crop((l+pad,t+pad,r-pad+1,b-pad+1)).convert("L")
    cell=cell.resize((2*cell.width,2*cell.height),Image.Resampling.LANCZOS)
    return ImageOps.expand(cell,20,255),(l/w,t/h,r/w,b/h)


def _cell_review(candidates,evidence,boxes,attempts,images,family,strong,support,runs,dpis,output):
    if len(boxes)!=3 or len(evidence)!=3 or len({e["value"] for e in evidence})!=1:
        return
    value=evidence[0]["value"]
    floor=max(90,strong)
    if not re.fullmatch("[0-9]{8,32}",value) or looks_like_vat_registration(value):
        return
    if any(e["field_key"]!="invoice_serial" or e.get("confidence") is None
           or not floor<=e["confidence"]<=100 for e in evidence):
        return
    if _current_decision(candidates+evidence,family,runs,strong,support,dpis).accepted:
        return
    primary=select_primary_candidates(candidates,family)
    rivals=[c for c in primary if c["value"]!=value]
    if not rivals or len(rivals)>3 or any(c["source"]!="tesseract" or
            c["field_key"]!="invoice_serial" for c in rivals):
        return
    if len({c["value"] for c in rivals})!=len(rivals):
        return
    scales=[int(e["run_key"].split(":")[1]) for e in evidence]
    if len({images[d].size for d in scales})!=3:
        return
    bounds=[]
    for d,box in zip(scales,boxes):
        data=_bounded_cell(images[d],box)
        if data is None:
            _note("cell_not_isolated",dpi=d)
            return
        crop,rect=data
        if any(not _same_region(rect,prior) for prior in bounds):
            return
        bounds.append(rect)
        a=recognize_image(crop,dpi=d,psm=7,profile="invoice_cell")
        output.append(a)
        token=_isolated_word(a)
        _note("gray_cell",dpi=d,box=rect,token=token)
        if not token or token[0]!=value or token[1] is None or not floor<=token[1]<=100:
            return
    def agrees(c):
        pos=_word_position(c,attempts,images)
        return (c["value"]==value and pos and _same_region(pos,boxes[0])
                and floor<=c["confidence"]<=100)
    full=any(agrees(c) for c in primary)
    suffix=False
    for c in rivals:
        text=c["value"]
        score=c.get("confidence")
        pos=_word_position(c,attempts,images)
        if not re.fullmatch("[0-9]+",text) or len(text)*2>len(value):
            return
        if score is not None and not 0<=score<=100:
            return
        if score is not None and score>=80:
            # A one-character box on the vertical rule, with blank interior
            # margin confirmed on all three rasters. Do not ignore same-row
            # digits solely because they fall outside a red bounding box.
            if not (full and len(rivals)==1 and len(text)==1 and pos and
                    all(pos[0]>box[2]+.004 and pos[0]<rect[2]<=pos[2]+.002
                        and pos[2]<=rect[2]+.004 and pos[1]<box[3] and pos[3]>box[1]
                        for rect,box in zip(bounds,boxes))):
                return
        elif score is not None and score>=50:
            if 4<=len(text) and value.endswith(text) and score>=max(50,support):
                suffix=True
            elif not (pos and len(text)==1 and all(
                    box[0]<=pos[0]<pos[2]<=box[2] and box[1]<=pos[1]<pos[3]<=box[3]
                    and pos[3]-pos[1]<.25*(box[3]-box[1]) for box in boxes)):
                return
        elif len(text)>2:
            return
    if not (full or suffix):
        return
    kept=[c for c in candidates if all(c is not rival for rival in rivals)]
    decision=_current_decision(kept+evidence,family,runs,strong,support,dpis)
    if decision.accepted and decision.value==value:
        _note("cell_verified",excluded=[(c["value"],c.get("confidence"),c["run_key"]) for c in rivals])
        candidates[:]=kept


def _short_gray(page,votes,images,output,strong):
    # Advisory only. No change to the conflicting source readings.
    if len(votes)!=2 or not _same_region(votes[0][2],votes[1][2]):
        return
    if len({v[1] for v in votes})!=2 or not all(1<=len(v[1])<=4 for v in votes):
        return
    boxes=[v[2] for v in votes]
    l,t,r,b=[fn(q[i] for q in boxes) for i,fn in enumerate((min,min,max,max))]
    if not (.003<=r-l<=.08 and .002<=b-t<=.03):
        return
    sizes=set()
    reads=[]
    for dpi in (170,260,320):
        im=images.get(dpi) or render_page_image(page,dpi=dpi,max_pixels=settings.OCR_MAX_PIXELS)
        if im.size in sizes:
            return
        sizes.add(im.size)
        w,h=im.size
        pad=max(1,round((b-t)*h*.15))
        crop=im.crop((round(l*w)-pad,round(t*h)-pad,round(r*w)+pad,round(b*h)+pad)).convert("L")
        crop=ImageOps.expand(crop.resize((2*crop.width,2*crop.height),Image.Resampling.LANCZOS),20,255)
        a=recognize_image(crop,dpi=dpi,psm=7,profile="invoice_short_gray")
        output.append(a)
        token=_isolated_word(a)
        _note("short_gray_only",dpi=dpi,token=token)
        if token and token[0] in {v[1] for v in votes} and token[1] is not None and max(90,strong)<=token[1]<=100:
            reads.append(token[0])
    if len(reads)==3 and len(set(reads))==1:
        _note("manual_suggestion_only",value=reads[0])


def _short_probe(votes,images,output):
    # Diagnostic only. Two modes on a single raster never count as two votes.
    if len(votes)!=2 or not _same_region(votes[0][2],votes[1][2]):
        return
    if not all(1<=len(v[1])<=4 for v in votes):
        return
    for dpi,_,box in votes:
        im=images[dpi]
        coords=tuple(round(n*im.size[i%2]) for i,n in enumerate(box))
        crop=_serial_crop(im,coords,im.size)
        if crop is None:
            continue
        for mode in (7,8):
            a=recognize_image(crop,dpi=dpi,psm=mode,profile="invoice_short_probe")
            output.append(a)
            _note("short_probe_only",dpi=dpi,psm=mode,token=_isolated_word(a))


def _region_rescue(page,candidates,attempts,images,doc_type,support,strong,minimum_runs,required_dpis):
    if doc_type not in _INVOICE_TYPES or len(images)<2:
        _note("ineligible", family=doc_type, images=len(images))
        return [],[]
    # Keep prior approvals. Contested fields may be measured independently.
    before=_current_decision(candidates,doc_type,minimum_runs,strong,support,required_dpis)
    _note("initial", reason=before.reason)
    if before.accepted:
        return [],[]
    # Highest two configured actual raster sizes; third high-DPI render is
    # bounded and attempted only if the first two cropped numbers agree.
    dpis=[];sizes=set()
    for dpi in sorted(images,reverse=True):
        if images[dpi].size not in sizes:
            dpis.append(dpi);sizes.add(images[dpi].size)
        if len(dpis)==2:
            break
    if len(dpis)<2 or dpis[0]>320:
        _note("insufficient_distinct_rasters")
        return [],[]
    output=[]
    anchors=[]
    for a in attempts:
        if a.profile not in {"balanced","sharp","clean",_HEADER_PROFILE} or a.dpi not in dpis:
            continue
        anchors.extend(_layout_anchors(a,images[a.dpi].size))
    anchor=_confirmed_anchor(anchors)
    # The sparse header pass is substantially smaller than another full-page
    # OCR. For Arabic number labels use fresh header geometry in both DPIs.
    if not anchor or anchor[0]=="invoice_number":
        seen={a.dpi for a in attempts if a.profile==_HEADER_PROFILE}
        for dpi in dpis:
            if dpi in seen:
                continue
            im=images[dpi]
            head=im.crop((0,0,im.width,round(im.height*.36)))
            a=recognize_image(head,dpi=dpi,psm=11,profile=_HEADER_PROFILE)
            output.append(a)
            anchors.extend(_layout_anchors(a,im.size))
        anchor=_confirmed_anchor(anchors)
    if anchor is None and doc_type in {"tax_invoice","sales_invoice","invoice"}:
        _english_serial_labels(images,dpis,output,anchors)
        anchor=_confirmed_anchor(anchors)
    if anchor is None and "ara" in getattr(settings,"OCR_LANGUAGES","").split("+"):
        for dpi in dpis:
            im=images[dpi]
            a=recognize_image(im.crop((0,0,im.width,round(im.height*.36))),
                              dpi=dpi,psm=6,profile="invoice_label_ar")
            output.append(a)
            anchors.extend(_layout_anchors(a,im.size))
        anchor=_confirmed_anchor(anchors)
        _note("arabic_label_pass", anchors=len(anchors))
    if anchor is None:
        _note("ambiguous_or_missing_label", anchors=len(anchors))
        return output,[]
    _note("label_confirmed", field=anchor[0])
    field,x,y,hh,selected=anchor
    # Red serial rescue is available only for the explicit serial field.
    faint=False
    red = field=="invoice_serial"
    prepared={}
    if red:
        for dpi in dpis:
            data=_red_field_crop(images[dpi],x,y,hh)
            if data is not None:
                prepared[dpi]=data
        if len(prepared)!=2:
            _note("red_band_unconfirmed", dpis=list(prepared))
            # An Arabic label may lie to the right of a second, English
            # label. Relocate the left edge using two English observations.
            if not any(a.profile=="invoice_label_en" for a in output):
                _english_serial_labels(images,dpis,output,anchors)
            alt=_confirmed_anchor(anchors)
            if (alt and alt[0]==field and alt[4][0][1]=="en"
                    and abs(alt[2]-y)<=.009 and abs(alt[1]-x)<=.18):
                _,x,y,hh,selected=alt
                prepared={d:_red_field_crop(images[d],x,y,hh) for d in dpis}
                red=all(prepared.values())
                _note("english_red_retry", success=red)
            else:
                red=False
            if not red:
                # Faint ink is eligible only if there was no normal band
                # at either DPI and an English serial label is confirmed.
                if selected[0][1]=="en" and not any(prepared.values()):
                    prepared={d:_red_field_crop(images[d],x,y,hh,faint=True) for d in dpis}
                    red=all(prepared.values())
                    faint=red
                    _note("faint_band_retry", success=red)
                if not red:
                    field,x,y,hh,selected=anchor
    black_box=None; black_value=None
    if not red:
        prepared={}
        # For non-red values, including short purchase invoice numbers, the
        # two separate header/whole-page labels must already agree on the
        # exact adjacent numeric token and its geometry.
        votes=[]
        for a in selected:
            token=_adjacent_black_token(a,images[a[5]].size,max(50,support))
            if token:
                votes.append((a[5],*token))
        if len({v[0] for v in votes})<2 or len({v[1] for v in votes})!=1:
            _note("adjacent_token_disagreement", votes=len(votes))
            if field=="invoice_number":
                _short_probe(votes,images,output)
                try:
                    _short_gray(page,votes,images,output,strong)
                except Exception as exc:
                    _note("gray_probe_unavailable",error=type(exc).__name__)
            return output,[]
        if not all(_same_region(votes[0][2],v[2]) for v in votes):
            return output,[]
        black_value=votes[0][1]
        black_box=tuple(statistics.median(v[2][i] for v in votes) for i in range(4))
    def make_crop(im):
        if red:
            return _red_field_crop(im,x,y,hh,faint=faint)
        w,h=im.size
        b=tuple(round(v*(w if i%2==0 else h)) for i,v in enumerate(black_box))
        result=_serial_crop(im,b,im.size)
        return (result,black_box) if result is not None else None
    evidence=[]; boxes=[]
    def take(im,dpi):
        data=prepared.get(dpi) or make_crop(im)
        if data is None:
            _note("crop_unavailable", dpi=dpi)
            return False
        crop,box=data
        if boxes and not all(_same_region(box,prior) for prior in boxes):
            _note("geometry_changed", dpi=dpi)
            return False
        boxes.append(box)
        _note("field_box", dpi=dpi, box=box)
        read=recognize_image(crop,dpi=dpi,psm=7,profile=_REGION_PROFILE)
        output.append(read)
        numeric=_isolated_word(read)
        _note("crop", dpi=dpi, token=numeric, error=bool(read.error))
        if numeric is None:
            return False
        value,confidence=numeric
        if black_value is not None and value!=black_value:
            return False
        # The underlying result, not the expected number, is persisted.
        evidence.append(dict(source="tesseract",run_key=f"tesseract:{dpi}:7:{_REGION_PROFILE}",
            value=value,display_value=value,label="Invoice Serial" if field=="invoice_serial" else "رقم الفاتورة",
            context=f"Verified adjacent invoice field; {'red ink' if red else 'black token'}; independent label at two DPIs",
            confidence=confidence,field_key=field,priority=114 if field=="invoice_serial" else 105,line_box=None))
        return confidence is not None and math.isfinite(float(confidence)) and confidence>=max(50,support)
    for dpi in dpis:
        if not take(images[dpi],dpi):
            return output,evidence
    if len({e["value"] for e in evidence})!=1 or not any(e["confidence"]>=max(80,strong) for e in evidence):
        _note("first_pair_disagreement_or_weak")
        return output,evidence
    third=max(320,dpis[0]+60)
    if third>360 or third in dpis:
        return output,evidence
    try:
        im=images.get(third) or render_page_image(page,dpi=third,max_pixels=settings.OCR_MAX_PIXELS)
    except Exception:
        return output,evidence
    if im.size in sizes:
        _note("duplicate_third_raster")
        return output,evidence
    if abs((im.width/im.height)/(images[dpis[0]].width/images[dpis[0]].height)-1)>.015:
        return output,evidence
    take(im,third)
    _note("field_reads_complete", count=len(evidence))
    if faint and (len(evidence)!=3 or any(e["confidence"] is None or not max(80,strong)<=e["confidence"]<=100 for e in evidence)):
        return output,[]
    if before.reason=="conflicting_candidates":
        _spatial_review(candidates,evidence,boxes,attempts,images,doc_type,strong,support,minimum_runs,required_dpis)
        if red and not faint:
            try:
                _cell_review(candidates,evidence,boxes,attempts,{**images,third:im},doc_type,
                             strong,support,minimum_runs,required_dpis,output)
            except Exception as exc:
                _note("cell_unavailable",error=type(exc).__name__)
    return output,evidence


def _refine_unknown_invoice_type(attempts,images):
    # An unknown first-page family may result from the OCR missing an Arabic
    # title in the full-page text. Only two independent matching *headings*
    # can refine it; never turn a journal/return or arbitrary label into an invoice.
    if any(classify_document_type(a.text).code in {"journal_entry","purchase_return","document"}
           for a in attempts if a.profile in {"balanced","sharp","clean"} and a.text):
        return [],None
    headings={
        "purchase_invoice": {"فاتوره المشتريات","فاتوره مشتريات","فاتوره المشتريات المحليه","local purchase invoice","purchase invoice","فواتير المشتريات"},
        "tax_invoice": {"فاتوره ضريبيه","tax invoice"},
        "sales_invoice": {"فاتوره مبيعات","sales invoice","فاتوره بيع"},
    }
    output=[];votes=[];sizes=set()
    for dpi in sorted(images,reverse=True):
        im=images[dpi]
        if im.size in sizes:
            continue
        sizes.add(im.size)
        a=recognize_image(im.crop((0,0,im.width,round(im.height*.36))),dpi=dpi,psm=11,profile=_HEADER_PROFILE)
        output.append(a)
        t=classify_document_type(a.text)
        if not a.error and t.code in headings and any(
                normalize_arabic_text(m).casefold() in {normalize_arabic_text(v).casefold() for v in headings[t.code]}
                for m in t.matched_signals):
            votes.append(t)
        if len(output)>=2:
            break
    if len(votes)==2 and votes[0].code==votes[1].code:
        return output,votes[0]
    return output,None


def _current_decision(candidates,doc_type,minimum_runs,strong,support,required_dpis):
    primary=select_primary_candidates(candidates,doc_type)
    return decide_document_number([
        CandidateEvidence(r["value"],r["source"],r["run_key"],r.get("confidence"),r.get("field_key",""))
        for r in primary],minimum_ocr_runs=minimum_runs,minimum_confidence=strong,
        support_confidence=support,minimum_distinct_dpis=required_dpis)


def _append_candidates(
    target: list[dict],
    text: str,
    source: str,
    run_key: str,
    confidence: float | None,
    line_confidences: tuple[float, ...] = (),
    line_boxes: tuple[tuple[int, int, int, int], ...] = (),
    line_word_confidences: tuple[tuple[tuple[str, float | None], ...], ...] | None = None,
) -> None:
    for candidate in extract_number_candidates(text):
        candidate_confidence = confidence
        if source == "tesseract":
            if line_word_confidences:
                # Use the confidence of the exact word holding the identifier.
                # If no exact OCR word matches, keep confidence unknown rather
                # than inheriting the label's higher line-average confidence.
                candidate_confidence = None
                if 0 <= candidate.line_index < len(line_word_confidences):
                    target_value = normalize_number(candidate.normalized_value)
                    matching_scores = [
                        float(word_confidence)
                        for word, word_confidence in line_word_confidences[candidate.line_index]
                        if word_confidence is not None
                        and _confidence_token(word) == target_value
                    ]
                    if matching_scores:
                        candidate_confidence = min(matching_scores)
            elif line_confidences:
                # Compatibility for older direct callers and mocked OCR attempts.
                if 0 <= candidate.line_index < len(line_confidences):
                    candidate_confidence = line_confidences[candidate.line_index]
        target.append({
            "source": source,
            "run_key": run_key,
            "value": candidate.normalized_value,
            "display_value": candidate.value,
            "label": candidate.label,
            "context": candidate.context,
            "confidence": candidate_confidence,
            "field_key": candidate.field_key,
            "priority": candidate.priority,
            "line_box": line_boxes[candidate.line_index] if 0 <= candidate.line_index < len(line_boxes) else None,
        })


def _decision_signals(
    candidates: list[dict], document_type: str,
    support_confidence: float, strong_confidence: float,
) -> tuple[set[str], set[str], set[int], set[str]]:
    primary = select_primary_candidates(candidates, document_type)
    support = [
        item for item in primary
        if item["source"] == "pdf_text"
        or (item.get("confidence") is not None and float(item["confidence"]) >= support_confidence)
    ]
    strong = [
        item for item in support
        if item["source"] == "pdf_text"
        or (item.get("confidence") is not None and float(item["confidence"]) >= strong_confidence)
    ]
    values = {item["value"] for item in support}
    strong_values = {item["value"] for item in strong}
    full_page = [
        item for item in support
        if item["source"] == "tesseract" and not item["run_key"].endswith((":label_focus", ":serial_field_focus"))
    ]
    runs = {item["run_key"] for item in full_page}
    dpis = {
        int(item["run_key"].split(":", 2)[1])
        for item in full_page
        if item["run_key"].startswith("tesseract:")
    }
    return values, runs, dpis, strong_values


def _header_value(attempt, credit):
    """Only take the numeric word on the same row, immediately left of the label."""
    words = [(_confidence_token(word) if any(c.isdigit() for c in word) else _label_word(word), score, box)
             for word, score, box in attempt.word_boxes]
    labels = ("تسلسل", "الاشعار") if credit else ("رقم", "الفاتوره")
    values = []
    for right, _, rb in words:
        if right != labels[0]:
            continue
        for left, _, lb in words:
            height = max(rb[3] - rb[1], lb[3] - lb[1])
            if left != labels[1] or not _word_row_overlap(rb, lb) or not 0 <= rb[0] - lb[2] <= 2 * height:
                continue
            row = [(word, score, box) for word, score, box in words if _word_row_overlap(lb, box)]
            if any(word in {"المورد", "العميل", "مرجع", "الضريبي"} for word, _, _ in row):
                continue
            for word, score, box in row:
                if any(other.isdigit() and (confidence or 0) >= 80 and 0 <= box[0] - bounds[2] < height * .5
                       for other, confidence, bounds in row):
                    continue
                if (re.fullmatch(r"[0-9]{6,20}", word) and not looks_like_vat_registration(word)
                        and 0 <= lb[0] - box[2] <= (12 if credit else 2) * height):
                    values.append((word, score, box))
    return values[0] if len(values) == 1 else None


def _match_heading(image, dpi, expected):
    # Retry as a raw line if the colon or table border disrupts segmentation.
    for psm in (7, 13):
        title = recognize_image(image, dpi=dpi, psm=psm, profile="invoice_roi_focus")
        words = [(word, score or 0) for text, score, _ in title.word_boxes
                 if (word := _label_word(text))]
        # Capital I and lowercase l are nearly indistinguishable in these scans.
        if (not title.error and len(words) >= 2 and words[0][0] in {"invoice", "lnvoice"}
                and words[1][0] == expected and max(words[0][1], words[1][1]) >= 80):
            return title
    return None


def _english_header(page):
    """Confirm a printed field independently of document order or the filename."""
    for locate, field, label, scales in (
        (boxed_number, "invoice_number", "Invoice Number", (300, 320, 340, 260, 280)),
        (faint_serial, "invoice_serial", "Invoice Serial", (220, 260, 300)),
    ):
        attempts, candidates = [], []
        for dpi in scales:
            crops = locate(page, dpi, settings.OCR_MAX_PIXELS)
            if not crops:
                continue
            heading, cell = crops
            title = _match_heading(heading, dpi, label.split()[1].lower())
            if not title:
                continue
            read = recognize_image(cell, dpi=dpi, psm=7, profile="invoice_cell")
            token = _isolated_word(read)
            if not token or not 8 <= len(token[0]) <= 20:
                continue
            value, score = token
            if score is None or score < max(80, settings.OCR_MIN_WORD_CONFIDENCE):
                continue
            if candidates and candidates[0]["value"] != value:
                return None
            attempts.extend((title, read))
            candidates.append({
                "source": "tesseract", "run_key": f"tesseract:{dpi}:7:invoice_cell",
                "value": value, "display_value": value, "confidence": score,
                "label": label, "context": f"{label} {value}", "priority": 105,
                "line_box": None, "field_key": field,
            })
            if len(candidates) >= max(2, settings.OCR_AUTO_APPROVAL_MIN_RUNS):
                text = "\n".join(item["context"] for item in candidates)
                return RecognitionBundle("", tuple(attempts), tuple(candidates), "invoice",
                                         stopped_early=True, stop_reason="invoice_header"), text
    return None


def recognize_invoice_header(page):
    """Read the labelled number in a scanned Arabic invoice or credit-note header."""
    import pymupdf as fitz
    if not isinstance(page, fitz.Page) or page.get_text("text").strip():
        return None
    width, height = page.rect.width, page.rect.height
    if not .63 < width / max(1, height) < .8:
        return None
    for credit, region in ((False, (.71, .154, .995, .22)), (True, (.665, .101, .99, .14))):
        x, y, right, bottom = region
        attempts, candidates = [], []
        scales = (220, 260, 300, 340) if credit else (220, 300, 260, 340, 240)
        for dpi in scales:
            if not credit and dpi in (260, 340, 240):
                clip = fitz.Rect(.74 * width, .168 * height, width, .206 * height)
            else:
                clip = fitz.Rect(x * width, y * height, right * width, bottom * height)
            if clip.get_area() * (dpi / 72) ** 2 > settings.OCR_MAX_PIXELS:
                return None
            pix = page.get_pixmap(dpi=dpi, clip=clip, colorspace=fitz.csGRAY)
            image = Image.frombytes("L", (pix.width, pix.height), pix.samples)
            attempt = recognize_image(image, dpi=dpi, psm=6, profile="invoice_header")
            attempts.append(attempt)
            result = _header_value(attempt, credit)
            if not result:
                if len(attempts) >= 4 and not candidates:
                    break
                continue
            value, score, box = result
            if credit:
                # The note serial has its own boxed cell above the referenced invoice.
                cell = fitz.Rect(.694 * width, .113 * height, .814 * width, .128 * height)
                if not cell.contains(fitz.Point(clip.x0 + (box[0] + box[2]) * 36 / dpi,
                                                clip.y0 + (box[1] + box[3]) * 36 / dpi)):
                    continue
                pix = page.get_pixmap(dpi=dpi, clip=cell, colorspace=fitz.csGRAY)
                image = Image.frombytes("L", (pix.width, pix.height), pix.samples)
                attempt = recognize_image(image, dpi=dpi, psm=7, profile="note_number")
                attempts.append(attempt)
                if len(attempt.word_boxes) != 1:
                    continue
                token, score, box = attempt.word_boxes[0]
                value = _confidence_token(token)
                if not re.fullmatch(r"[0-9]{6,20}", value) or looks_like_vat_registration(value):
                    continue
            if score is None or score < max(80, settings.OCR_MIN_WORD_CONFIDENCE):
                continue
            if candidates and candidates[0]["value"] != value:
                return None
            candidates.append({
                "source": "tesseract", "run_key": f"tesseract:{dpi}:{attempt.psm}:{attempt.profile}",
                "value": value, "display_value": value, "confidence": score,
                "label": "تسلسل الإشعار" if credit else "رقم الفاتورة",
                "context": attempt.text, "priority": 100, "line_box": box,
                "field_key": "invoice_serial" if credit else "invoice_number",
            })
            if len(candidates) >= max(2, settings.OCR_AUTO_APPROVAL_MIN_RUNS):
                text = "\n".join(item.text for item in attempts)
                return RecognitionBundle("", tuple(attempts), tuple(candidates), "invoice",
                                         stopped_early=True, stop_reason="invoice_header"), text
    return _english_header(page)


def full_page_passes() -> list[tuple[int, int, str]]:
    """The (dpi, psm, profile) readings recognize_first_page may ask for."""
    psms = list(dict.fromkeys(settings.OCR_PSM_MODES)) or [6, 11]
    return [(dpi, psm, "balanced" if index % 2 == 0 else "sharp")
            for index, psm in enumerate(psms) for dpi in dict.fromkeys(settings.OCR_DPI_STEPS)]


def recognize_first_page(page, ready=None) -> tuple[RecognitionBundle, str]:
    """Adaptive OCR: first-page classification, then bounded confirmation passes.

    The original embedded scan is extracted when the PDF page is a single
    full-page image. That avoids a costly render pass on common scanned archives.
    Automatic naming requires repeated support across configured DPI levels,
    including at least one strong exact-word read. A bounded serial-field pass
    may add two distinct-DPI exact-token confirmations under the decision policy. Conflicting primary
    identifiers are sent for review rather than resolved by majority vote.

    `ready` holds full-page readings made beforehand by idle workers. They are
    used in the usual order, so the result is the same as without them.
    """
    ready = ready or {}
    header = recognize_invoice_header(page)
    if header:
        return header
    pdf_text = page.get_text("text") or ""
    candidates: list[dict] = []
    _append_candidates(candidates, pdf_text, "pdf_text", "pdf_text", 100.0 if pdf_text else None)

    attempts: list[OCRAttempt] = []
    dpis = list(dict.fromkeys(settings.OCR_DPI_STEPS))
    psms = list(dict.fromkeys(settings.OCR_PSM_MODES))
    if not psms:
        psms = [6, 11]
    stopped_early = False
    stop_reason = ""
    doc_type = classify_document_type(pdf_text)
    last_image = None
    last_dpi = dpis[0] if dpis else 0
    images_by_dpi: dict[int, Image.Image] = {}

    minimum_runs = max(2, int(settings.OCR_AUTO_APPROVAL_MIN_RUNS))
    minimum_confidence = float(settings.OCR_MIN_WORD_CONFIDENCE)
    support_confidence = float(getattr(settings, "OCR_MIN_SUPPORT_CONFIDENCE", 50))

    required_dpis = min(2, max(1, len(dpis)))
    for psm_index, psm in enumerate(psms):
        # Run one segmentation mode across DPIs first. This obtains genuinely
        # independent resolution support before spending time on alternate PSMs.
        profile = "balanced" if psm_index % 2 == 0 else "sharp"
        for dpi in dpis:
            try:
                image = images_by_dpi.get(dpi)
                if image is None:
                    image = render_page_image(page, dpi=dpi, max_pixels=settings.OCR_MAX_PIXELS)
                    images_by_dpi[dpi] = image
                last_image = image
                last_dpi = dpi
            except Exception as exc:
                attempts.append(OCRAttempt(
                    dpi=dpi, psm=psm, text="", average_confidence=None, elapsed_ms=0,
                    error=f"RenderError: {type(exc).__name__}: {str(exc)[:400]}",
                    profile=profile,
                ))
                continue

            attempt = ready.get((dpi, psm, profile))
            if attempt is None:
                attempt = recognize_image(image, dpi=dpi, psm=psm, profile=profile)
            attempts.append(attempt)
            if attempt.text:
                _append_candidates(
                    candidates,
                    attempt.text,
                    "tesseract",
                    f"tesseract:{dpi}:{psm}:{profile}",
                    attempt.average_confidence,
                    attempt.line_confidences,
                    attempt.line_boxes,
                    attempt.line_word_confidences,
                )
                combined_for_type = "\n".join([pdf_text, *(item.text for item in attempts if item.text)])
                doc_type = classify_document_type(combined_for_type)

            values, runs, run_dpis, strong_values = _decision_signals(
                candidates, doc_type.code, support_confidence, minimum_confidence
            )
            if len(strong_values) > 1:
                stopped_early = True
                stop_reason = "conflicting_high_confidence_identifiers"
                break

            # Stop early only when the evidence has reached an approval tier.
            # Tier 1: two full-page runs across DPI with at least one strong read.
            # Tier 2: three supported full-page runs across DPI with one unanimous
            # labelled value; the decision engine separately verifies the same
            # consensus before auto-approving it.
            single_value = next(iter(values)) if len(values) == 1 else None
            strong_consensus = (
                single_value is not None
                and strong_values == {single_value}
                and len(runs) >= minimum_runs
                and len(run_dpis) >= required_dpis
            )
            medium_consensus = (
                single_value is not None
                and not strong_values
                and len(runs) >= max(3, minimum_runs)
                and len(run_dpis) >= required_dpis
            )
            if strong_consensus or medium_consensus:
                stopped_early = True
                stop_reason = (
                    "strong_cross_dpi_consensus"
                    if strong_consensus
                    else "three_run_medium_consensus"
                )
                break
        if stopped_early:
            break

    # A final dynamic verification pass is anchored to the OCR-detected line
    # containing the primary field label. This is not a fixed vendor/template
    # crop: its coordinates come from Tesseract's word boxes on the current page.
    # It sharpens the exact row carrying the identifier and can expose a conflict.
    current_primary = select_primary_candidates(candidates, doc_type.code)
    current_values = {item["value"] for item in current_primary}
    focus_enabled = bool(getattr(settings, "OCR_LABEL_FOCUS_ENABLED", True))
    # A dynamic crop is useful when the full-page reads are uncertain. Once
    # strong, unanimous, cross-DPI evidence already meets the approval rule,
    # another OCR subprocess adds latency without adding independent evidence.
    final_values, final_runs, final_dpis, final_strong = _decision_signals(
        candidates, doc_type.code, support_confidence, minimum_confidence
    )
    strong_full_page_ready = (
        len(final_values) == 1
        and final_strong == final_values
        and len(final_runs) >= minimum_runs
        and len(final_dpis) >= required_dpis
    )
    
    label_focus_attempted = False
    label_focus_confirmed = False

    if focus_enabled and not strong_full_page_ready:
        field_attempts, field_evidence = _serial_field_attempts(
            candidates, attempts, images_by_dpi, doc_type.code, minimum_confidence)
        attempts.extend(field_attempts)
        candidates.extend(field_evidence)
        if field_attempts:
            label_focus_attempted = True
            values = {row["value"] for row in field_evidence}
            label_focus_confirmed = (
                len(field_evidence) == 2 and len(values) == 1
                and all(row["confidence"] is not None and row["confidence"] >= support_confidence
                        for row in field_evidence)
                and any(row["confidence"] >= minimum_confidence for row in field_evidence)
                and values == final_strong
            )

    # Select the best OCR candidate across all DPI levels.
    # Its bounding box must always be applied to the matching DPI image.
    if focus_enabled and not strong_full_page_ready and current_primary and not label_focus_attempted:
        focus_options = []

        for item in current_primary:
            line_box = item.get("line_box")
            run_key = item.get("run_key", "")

            if not line_box or not run_key.startswith("tesseract:"):
                continue

            parts = run_key.split(":")
            if len(parts) < 2:
                continue

            try:
                focus_dpi = int(parts[1])
            except (TypeError, ValueError):
                continue

            focus_image = images_by_dpi.get(focus_dpi)
            if focus_image is None:
                continue

            confidence = item.get("confidence")
            score = float(confidence) if confidence is not None else -1.0

            focus_options.append(
                (score, focus_dpi, item, focus_image)
            )

        focus_choice = max(
            focus_options,
            key=lambda option: option[0],
            default=None,
        )

        if focus_choice is not None:
            _, focus_dpi, focus_candidate, focus_image = focus_choice
            label_focus_attempted = True

            x0, y0, x1, y1 = focus_candidate["line_box"]
            width, height = focus_image.size

            pad_x = max(36, int((x1 - x0) * 0.18), int(width * 0.025))
            pad_y = max(14, int((y1 - y0) * 0.70))

            box = (
                max(0, x0 - pad_x),
                max(0, y0 - pad_y),
                min(width, x1 + pad_x),
                min(height, y1 + pad_y),
            )

            if box[2] - box[0] >= 60 and box[3] - box[1] >= 24:
                focused = focus_image.crop(box)

                if focused.width < 1800:
                    scale = min(2.0, 1800 / max(focused.width, 1))
                    focused = focused.resize(
                        (
                            max(1, int(focused.width * scale)),
                            max(1, int(focused.height * scale)),
                        ),
                        resample=Image.Resampling.LANCZOS,
                    )

                focus_attempt = recognize_image(
                    focused,
                    dpi=focus_dpi,
                    psm=7,
                    profile="label_focus",
                )
                attempts.append(focus_attempt)

                if focus_attempt.text:
                    focus_start = len(candidates)

                    _append_candidates(
                        candidates,
                        focus_attempt.text,
                        "tesseract",
                        f"tesseract:{focus_dpi}:7:label_focus",
                        focus_attempt.average_confidence,
                        focus_attempt.line_confidences,
                        focus_attempt.line_boxes,
                        focus_attempt.line_word_confidences,
                    )

                    focus_candidates = select_primary_candidates(
                        candidates[focus_start:],
                        doc_type.code,
                    )
                    focus_values = {
                        item["value"] for item in focus_candidates
                    }

                    label_focus_confirmed = (
                        len(focus_values) == 1
                        and focus_values == current_values
                    )

    combined_text = "\n\n".join(
        part for part in [pdf_text, *(attempt.text for attempt in attempts if attempt.text and attempt.profile != "serial_field_focus")] if part
    )
    doc_type = classify_document_type(combined_text)
    if focus_enabled:
        try:
            if doc_type.code=="unknown":
                # Do not reclassify a page on which multiple identifier
                # families are actually present in the existing candidates.
                current_fields={c.get("field_key") for c in candidates}
                existing=_current_decision(candidates,doc_type.code,minimum_runs,
                                           minimum_confidence,support_confidence,required_dpis)
                if not existing.accepted and existing.reason!="conflicting_candidates" and not current_fields.intersection({"journal_number","return_number","document_number"}):
                    header_attempts,refined=_refine_unknown_invoice_type(attempts,images_by_dpi)
                    attempts.extend(header_attempts)
                    if refined is not None:
                        doc_type=refined
            extra,extra_evidence=_region_rescue(page,candidates,attempts,images_by_dpi,doc_type.code,
                                                support_confidence,minimum_confidence,minimum_runs,required_dpis)
        except Exception as exc:
            # This optional rescue must never invalidate a correct split or
            # fail an otherwise safely reviewable document.
            _note("exception", error=type(exc).__name__)
            logger.warning("INVOICE_REGION_RESCUE_FAILED: %s",type(exc).__name__,exc_info=True)
            extra,extra_evidence=[],[]
        attempts.extend(extra)
        candidates.extend(extra_evidence)
        if extra:
            label_focus_attempted=True
            final_decision=_current_decision(candidates,doc_type.code,minimum_runs,
                                             minimum_confidence,support_confidence,required_dpis)
            if final_decision.reason=="verified_invoice_region_cross_dpi":
                label_focus_confirmed=True
    return RecognitionBundle(
        pdf_text=pdf_text,
        attempts=tuple(attempts),
        candidates=tuple(candidates),
        document_type=doc_type.code,
        type_confidence=doc_type.confidence,
        stopped_early=stopped_early,
        stop_reason=stop_reason,
        label_focus_attempted=label_focus_attempted,
        label_focus_confirmed=label_focus_confirmed,
    ), combined_text
