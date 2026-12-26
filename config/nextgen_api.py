"""DEV bridge: owner-scoped reads and allowlisted native write operations."""
from django.http import JsonResponse, Http404
from django.contrib.messages import get_messages, ERROR, WARNING, SUCCESS
from apps.quality.models import DocumentQualityReport
from apps.review import center as review_center
from django.db.models import Case, When, Value, IntegerField
from apps.audit.models import AuditEvent
from apps.processing.cancellation import CANCELLED_STAGES, MARKER
from apps.processing.queue_policy import reservation_recoverable
from django.utils import timezone
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from apps.ingestion.filename_checks import normalize_search_upload_filename
from apps.ingestion.constants import SINGLE_DOCUMENT_MODE
from django.db import transaction
from django.shortcuts import get_object_or_404
from apps.documents import views as document_views, downloads as document_downloads
from django.conf import settings
from django.urls import resolve
from django.utils.dateparse import parse_time
from apps.ingestion import views as ingestion_views
from apps.ingestion import lifecycle_views, bulk_downloads
from django.core.paginator import Paginator
from django.db.models import Q, Count, Sum, F
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_protect
from django.middleware.csrf import get_token
from django.utils.dateparse import parse_date
from apps.ingestion.models import Upload, ProcessingJob
from apps.documents.models import Document
from apps.processing.task_center import visible_jobs
from apps.processing.cancellation import lifecycle
from apps.processing.queue_policy import priority
from apps.processing.queue_manager import paused, control_job, set_paused, cancel_all_owned

ROUTES = {'upload':'upload_pdf','uploads':'upload_list','upload_trash':'upload_trash','docs':'document_list','doc_trash':'document_trash','review':'review_center','tasks':'task_center','admin':'admin:index','dashboard':'dashboard','login':'login','export':'export_documents_csv'}
METRICS = ('total_seconds','barcode_scan_seconds','split_ocr_seconds','ocr_total_seconds','ocr_cache_hits','barcode_cache_hit','resource_ocr','resource_ocr_batches','resource_barcode','quality','sequence_audit','coverage','checkpoints','checkpoint','split_manifest_sha256','split_manifest_reused')

def links(names, **kwargs):
    return {key: reverse(name, kwargs=kwargs or None) for key,name in names.items()}

def upload_row(u):
    return dict(id=u.pk, name=u.original_filename, status=u.status, created=u.created_at, pages=u.total_pages, separators=u.separator_pages, documents=u.document_count, barcode=u.separator_barcode, bytes=u.file_size_bytes, deleted_at=u.deleted_at, mode='single_document' if u.separator_barcode==SINGLE_DOCUMENT_MODE else 'barcode', links=links({'detail':'upload_detail','source':'download_source','zip':'download_upload_documents_zip'},upload_id=u.pk))

def doc_row(d):
    return dict(id=d.pk, upload_id=d.upload_id, upload=d.upload.original_filename, ordinal=d.ordinal, number=d.document_number, name=d.display_name, type=d.type_label,type_key=d.document_type, status=d.status, pages=d.page_count, start=d.start_page,end=d.end_page, review=d.review_required, reason=d.review_reason_display, confidence=d.confidence, date=d.document_date_text, supplier=d.supplier_name, deleted=d.is_deleted, links=links({'detail':'document_detail','pdf':'document_pdf','download':'download_document','review':'review_document'},document_id=d.pk))

def task_row(j):
    m=j.phase_metrics if isinstance(j.phase_metrics,dict) else {}
    return dict(recoverable=reservation_recoverable(j,timezone.now()),reserved=bool(j.task_id) and j.status=="queued",id=j.upload_id,name=j.upload.original_filename,status=lifecycle(j.status,j.stage,j.last_error),stage=j.stage_label,progress=j.progress,priority=priority(m),attempts=j.attempt_count,heartbeat=j.heartbeat_at,updated=j.updated_at,last_error=j.last_error[:2000],elapsed_ms=j.elapsed_ms,pages_per_second=j.pages_per_second,metrics={k:m[k] for k in METRICS if k in m},links=links({'history':'task_history','detail':'upload_detail'},upload_id=j.upload_id))

def listing(qs, request, serialize):
    page=Paginator(qs,50).get_page(request.GET.get('page',1))
    return dict(rows=[serialize(x) for x in page],page=page.number,pages=page.paginator.num_pages,total=page.paginator.count)

@never_cache
@require_http_methods(["GET", "POST"])
@csrf_protect
def api(request, section):
    if not request.user.is_authenticated:
        return JsonResponse({'error':'authentication_required'},status=401)
    if request.method == 'POST':
        if section in ('upload-create','upload-duplicates','upload-delete','upload-zip'):
            return upload_action(request, section)
        if section in NATIVE_ACTIONS:
            return native_action(request, section)
        if section != 'task-control':
            return JsonResponse({'error':'method_not_allowed'},status=405)
        return task_control(request)
    if section in ('task-control','upload-create','upload-duplicates','upload-delete','upload-zip') or section in NATIVE_ACTIONS:
        return JsonResponse({'error':'method_not_allowed'},status=405)
    # Use the same owner scope and soft-delete exclusions as the native views.
    uploads=Upload.objects.filter(owner=request.user,deleted_at__isnull=True)
    docs=Document.objects.filter(upload__in=uploads,is_deleted=False)
    jobs=visible_jobs(request.user)
    q=request.GET.get('q','').strip()[:180]
    status=request.GET.get('status','')[:32]
    if section=='overview':
        naming=docs.filter(created_at__gte=timezone.now()-timedelta(days=30)).exclude(status='processing').aggregate(automatic=Count('id',filter=Q(status='identified',review_required=False,document_number__gt='')),human=Count('id',filter=Q(status='reviewed',review_required=False,document_number__gt='')),waiting=Count('id',filter=Q(review_required=True)))
        return JsonResponse(dict(csrf=get_token(request),user=request.user.get_username(),staff=request.user.is_staff,links=links({k:v for k,v in ROUTES.items() if k!='admin' or request.user.is_staff}),naming=naming,document_types=document_views.DOCUMENT_TYPE_LABELS,upload_limits=dict(barcode=settings.SEPARATOR_BARCODE,max_files=getattr(settings,'MAX_BATCH_FILES',25),max_file_mb=settings.MAX_UPLOAD_SIZE_MB,max_batch_mb=getattr(settings,'MAX_BATCH_SIZE_MB',2048)),counts=dict(uploads=uploads.count(),documents=docs.count(),pages=uploads.aggregate(n=Sum('total_pages'))['n'] or 0,review=docs.filter(review_required=True).count(),active=jobs.filter(status__in=['queued','running']).count()),recent=[upload_row(u) for u in uploads.order_by('-created_at','-pk')[:8]]))
    if section in ('uploads','upload-trash'):
        if section=='upload-trash': uploads=Upload.objects.filter(owner=request.user,deleted_at__isnull=False)
        if q:
            normalized=normalize_search_upload_filename(q)
            uploads=uploads.filter(Q(original_filename__icontains=q)|Q(search_normalized_filename__icontains=normalized)) if normalized else uploads.filter(original_filename__icontains=q)
        if status: uploads=uploads.filter(status=status)
        for key,op in [('from','gte'),('to','lte')]:
            raw=request.GET.get(key,'')
            if raw:
                try: day=parse_date(raw)
                except ValueError: day=None
                if day is None: return JsonResponse({'error':'invalid_date'},status=400)
                uploads=uploads.filter(**{'created_at__date__'+op:day})
        times=[]
        for key in ('time_from','time_to'):
            raw=request.GET.get(key,'')
            try: value=parse_time(raw) if raw else None
            except ValueError: value=None
            if raw and (value is None or value.tzinfo is not None): return JsonResponse({'error':'invalid_time'},status=400)
            times.append(value)
        start_time,end_time=times
        if start_time and end_time and start_time>end_time:
            uploads=uploads.filter(Q(created_at__time__gte=start_time)|Q(created_at__time__lte=end_time))
        else:
            if start_time: uploads=uploads.filter(created_at__time__gte=start_time)
            if end_time: uploads=uploads.filter(created_at__time__lte=end_time)
        for key,op in [('min_mb','gte'),('max_mb','lte')]:
            raw=request.GET.get(key,'')
            if raw:
                try:
                    size=Decimal(raw[:16])
                    if not size.is_finite() or not 0<=size<=1048576: raise ValueError()
                    uploads=uploads.filter(**{'file_size_bytes__'+op:int(size*1048576)})
                except (InvalidOperation,ValueError): return JsonResponse({'error':'invalid_size'},status=400)
        orders={'newest':('-created_at','-pk'),'oldest':('created_at','pk'),'name_asc':('original_filename','pk'),'name_desc':('-original_filename','pk'),'size_asc':('file_size_bytes','pk'),'size_desc':('-file_size_bytes','pk')}
        order=orders.get(request.GET.get('order'),orders['newest'])
        return JsonResponse(listing(uploads.order_by(*order),request,upload_row))
    if section in ('docs','review','doc-trash'):
        if section=='doc-trash':
            docs=Document.objects.filter(upload__in=uploads,is_deleted=True)
            if q: docs=docs.filter(Q(document_number__icontains=q)|Q(upload__original_filename__icontains=q))
            order=('-deleted_at','-pk')
        else:
            # Preserve the existing normalized filename, OCR text, and identifier search.
            original_get=request.GET
            params=original_get.copy()
            params['q']=q
            params.pop('upload',None)
            for old,new in [('from','upload_date_from'),('to','upload_date_to'),('time_from','upload_time_from'),('time_to','upload_time_to')]:
                if params.get(old): params[new]=params[old]
            request.GET=params
            try:
                docs,filters=document_views.filtered_documents_for_user(request)
            except (ValueError,OverflowError):
                return JsonResponse({'error':'invalid_filter'},status=400)
            finally:
                request.GET=original_get
            order=filters['orderings'][filters['order']]
            if section=='review':
                docs=docs.filter(review_required=True).exclude(status='processing').exclude(upload__status__in=('queued','processing'))
                docs=docs.annotate(review_priority=Case(When(review_reason__in=('conflicting_candidates','duplicate_number_in_upload'),then=Value(0)),When(review_reason='low_confidence_evidence',then=Value(1)),default=Value(2),output_field=IntegerField()))
                order=('review_priority','upload__created_at','upload_id','ordinal')
        if status: docs=docs.filter(status=status)
        if request.GET.get('upload_id'): docs=docs.filter(upload_id=valid_id(request.GET['upload_id']))
        if request.GET.get('type'): docs=docs.filter(document_type=request.GET['type'][:40])
        return JsonResponse(listing(docs.select_related('upload').order_by(*order),request,doc_row))
    if section=='samples':
        sample_rows,sample_counts=review_center._precision_sample_rows(request.user)
        if q:
            sample_rows=[x for x in sample_rows if q.casefold() in (x['document'].document_number+' '+x['document'].upload.original_filename).casefold()]
        result=listing(sample_rows,request,lambda x:dict(doc_row(x['document']),sample_batch=(x['sample_event'].metadata or {}).get('sample_batch','')))
        result['sample_counts']=sample_counts
        return JsonResponse(result)
    if section in ('document-info','document-pdf'):
        d=get_object_or_404(docs.select_related('upload'),pk=valid_id(request.GET.get('id','')))
        if section=='document-pdf':
            response=document_views.document_pdf(request,document_id=d.pk)
            if response.status_code==200 and response.get('Content-Type','').startswith('application/pdf'):
                response['X-Frame-Options']='SAMEORIGIN'
            return response
        return JsonResponse(document_info(d))
    if section=='activity':
        events=AuditEvent.objects.filter(actor=request.user)
        if q: events=events.filter(Q(action__icontains=q)|Q(entity_id__icontains=q))
        return JsonResponse(listing(events.order_by('-created_at','-pk'),request,lambda e:dict(id=e.pk,name=e.action,status=e.entity_type,created=e.created_at,entity_id=e.entity_id,links={},metadata=e.metadata)))
    if section in ('tasks','quality','checkpoints','performance'):
        if status=='cancelled': jobs=jobs.filter(status='failed',stage__in=CANCELLED_STAGES)
        elif status=='cancelling': jobs=jobs.filter(status='running',last_error=MARKER)
        elif status=='running': jobs=jobs.filter(status='running').exclude(last_error=MARKER)
        elif status=='failed': jobs=jobs.filter(status='failed').exclude(stage__in=CANCELLED_STAGES)
        elif status in ('queued','completed'): jobs=jobs.filter(status=status)
        if q: jobs=jobs.filter(upload__original_filename__icontains=q)
        result=listing(jobs.select_related('upload').order_by('-updated_at','-pk'),request,task_row)
        result['paused']=paused()
        if section=='performance': result['performance']=review_center._performance_summary(request.user,timezone.now()-timedelta(days=30))
        return JsonResponse(result)
    return JsonResponse({'error':'not_found'},status=404)


def task_control(request):
    action=request.POST.get('action','')
    if action not in ('pause','resume','cancel','cancel_all','low','normal','high','recover'):
        return JsonResponse({'error':'invalid_action'},status=400)
    if action in ('pause','resume','low','normal','high','recover') and not request.user.is_staff:
        return JsonResponse({'error':'staff_required'},status=403)
    try:
        if action in ('pause','resume'):
            set_paused(request.user,action=='pause')
        elif action=='cancel_all':
            if request.POST.get('confirm')!='YES':
                return JsonResponse({'error':'confirmation_required'},status=400)
            count=cancel_all_owned(request.user)
            return JsonResponse({'ok':True,'accepted_count':count})
        else:
            raw=request.POST.get('upload_id','')
            if not raw.isascii() or not raw.isdecimal() or len(raw)>18 or int(raw)<1:
                return JsonResponse({'error':'invalid_id'},status=400)
            uid=int(raw)
            if not visible_jobs(request.user).filter(upload_id=uid).exists():
                return JsonResponse({'error':'not_found'},status=404)
            if action in ('cancel','recover') and request.POST.get('confirm')!='YES':
                return JsonResponse({'error':'confirmation_required'},status=400)
            control_job(request.user,uid,action)
    except PermissionError:
        return JsonResponse({'error':'permission_denied'},status=403)
    except ValueError:
        return JsonResponse({'error':'state_conflict'},status=409)
    return JsonResponse({'ok':True})


def upload_action(request, section):
    """Delegate to existing authenticated native views. Never create/delete files here."""
    if section == 'upload-duplicates':
        return ingestion_views.check_duplicate_upload_names(request)
    if section == 'upload-create':
        response=ingestion_views.upload_pdf(request)
        if response.status_code in (301,302,303):
            match=resolve(response['Location'])
            if match.url_name=='upload_detail' and Upload.objects.filter(pk=match.kwargs['upload_id'],owner=request.user,deleted_at__isnull=True).exists():
                return JsonResponse({'ok':True,'upload_id':match.kwargs['upload_id']},status=201)
        # Native view renders its validation errors. Do not report success or expose HTML.
        return JsonResponse({'error':'upload_not_confirmed','native':reverse('upload_pdf')},status=400)
    raw=request.POST.getlist('upload_ids')
    if not raw or len(raw)>min(1000,max(1,int(getattr(settings,'SMARTARCHIVE_BULK_UPLOAD_MAX_UPLOADS',150)))) or any(not x.isascii() or not x.isdecimal() or len(x)>18 or int(x)<1 for x in raw):
        return JsonResponse({'error':'invalid_selection'},status=400)
    ids=set(map(int,raw))
    if Upload.objects.filter(owner=request.user,pk__in=ids,deleted_at__isnull=True).count()!=len(ids):
        return JsonResponse({'error':'not_found'},status=404)
    if section=='upload-zip':
        response=bulk_downloads.download_selected_uploads_zip(request)
        if response.status_code==200 and response.get('Content-Disposition','').lower().startswith('attachment'):
            return response
        return JsonResponse({'error':'zip_not_available','native':reverse('upload_list')},status=409)
    if section=='upload-delete':
        if request.POST.get('confirm')!='YES':
            return JsonResponse({'error':'confirmation_required'},status=400)
        lifecycle_views.delete_selected_uploads(request)
        if Upload.objects.filter(owner=request.user,pk__in=ids,deleted_at__isnull=False).count()==len(ids):
            return JsonResponse({'ok':True,'count':len(ids)})
        return JsonResponse({'error':'delete_not_confirmed','native':reverse('upload_list')},status=409)
    return JsonResponse({'error':'not_found'},status=404)


NATIVE_ACTIONS = {
    'upload-restore': 'restore_selected_uploads',
    'document-trash': 'document_delete',
    'document-restore': 'document_restore',
    'document-edit': 'document_update',
    'sample-confirm': 'confirm_precision_sample',
    'document-zip': 'download_selected',
    'upload-retry': 'retry_upload',
    'upload-refresh-naming': 'refresh_saved_naming',
}

def valid_id(raw):
    if not isinstance(raw,str) or not raw.isascii() or not raw.isdecimal() or len(raw)>18 or int(raw)<1:
        raise Http404('Invalid ID')
    return int(raw)

def selection(request, field, maximum=150):
    raw=request.POST.getlist(field)
    if not raw or len(raw)>maximum:
        raise Http404('Invalid selection')
    return list(dict.fromkeys(valid_id(x) for x in raw))

def document_info(d):
    return dict(row=doc_row(d), version=d.updated_at.isoformat(), fields={
        'document_number':d.document_number, 'document_type':d.document_type,
        'document_date_text':d.document_date_text,'supplier_name':d.supplier_name,
        'supplier_invoice_reference':d.supplier_invoice_reference},
        types=document_views.DOCUMENT_TYPE_LABELS, identifier_types=document_views.IDENTIFIER_LABELS,
        identifiers=list(d.identifiers.values('id','field_key','label','value','source','confidence','is_primary','is_verified')[:200]),
        candidates=list(d.number_candidates.values('id','field_key','value','label','source','confidence','accepted','context','page_number','line_box')[:200]),
        runs=list(d.ocr_runs.values('id','source','dpi','psm','average_confidence','elapsed_ms','cache_hit','error_message')[:100]),
        quality=DocumentQualityReport.objects.filter(document=d).values('overall_status','ocr_status','integrity_status','business_status','findings','metrics','evaluated_at').first(),
        decisions=list(d.review_decisions.values('previous_number','approved_number','decision','notes','created_at')[:100]),
        ocr_text=d.ocr_text[:100000],
        evidence_limited=True)

def call_native(request, route, **kwargs):
    # Resolve only a fixed route; preserve session, CSRF, owner, transaction and native audit logic.
    match=resolve(reverse(route,kwargs=kwargs or None))
    storage=get_messages(request)
    previous=list(storage)
    response=match.func(request,**match.kwargs)
    if response.status_code==200 and response.get('Content-Disposition','').lower().startswith('attachment'):
        return response
    messages=list(storage)[len(previous):]
    payload=[{'level':m.level,'text':str(m)} for m in messages]
    if response.status_code not in (301,302,303):
        return JsonResponse({'ok':False,'messages':payload,'error':'native_operation_not_confirmed'},status=409)
    # Redirect alone never proves success. Warning without success can indicate rejection.
    if any(m.level>=ERROR for m in messages) or not any(m.level==SUCCESS for m in messages):
        return JsonResponse({'ok':False,'messages':payload,'error':'native_operation_not_confirmed'},status=409)
    return JsonResponse({'ok':True,'messages':payload})

def native_action(request,section):
    if request.POST.get('confirm')!='YES' and section!='document-zip':
        return JsonResponse({'error':'confirmation_required'},status=400)
    route=NATIVE_ACTIONS[section]
    uploads=Upload.objects.filter(owner=request.user,deleted_at__isnull=True)
    docs=Document.objects.filter(upload__in=uploads)
    if section=='upload-restore':
        ids=selection(request,'upload_ids',min(1000,max(1,int(getattr(settings,'SMARTARCHIVE_BULK_UPLOAD_MAX_UPLOADS',150)))))
        if Upload.objects.filter(owner=request.user,deleted_at__isnull=False,pk__in=ids).count()!=len(ids): raise Http404('Unavailable')
        return call_native(request,route)
    if section=='document-zip':
        ids=selection(request,'document_ids',500)
        if docs.filter(is_deleted=False,pk__in=ids).count()!=len(ids): raise Http404('Unavailable')
        return call_native(request,route)
    uid=valid_id(request.POST.get('id',''))
    if section in ('upload-retry','upload-refresh-naming'):
        get_object_or_404(uploads,pk=uid)
        return call_native(request,route,upload_id=uid)
    with transaction.atomic():
        return document_mutation(request,section,route,docs,uid)

def document_mutation(request,section,route,docs,uid):
    # Keep version check and native write in the same transaction.
    d=get_object_or_404(docs.select_for_update(),pk=uid,is_deleted=(section=='document-restore'))
    if section in ('document-edit','sample-confirm') and request.POST.get('version')!=d.updated_at.isoformat():
        return JsonResponse({'error':'stale_document'},status=409)
    if section=='document-edit':
        required={'document_number','document_type','document_date_text','supplier_name','supplier_invoice_reference'}
        if not required.issubset(request.POST):
            return JsonResponse({'error':'incomplete_document'},status=400)
        # Native update converts posted identifiers into manual evidence. Only
        # submit genuinely changed values; never overwrite untouched OCR evidence.
        original_post=request.POST
        edited=original_post.copy()
        for ident in d.identifiers.all():
            key=f'identifier_{ident.pk}'
            if key in edited and edited[key]==ident.value: edited.pop(key)
        request.POST=edited
        try:
            result=call_native(request,route,document_id=uid)
        finally:
            request.POST=original_post
        d.refresh_from_db()
        if result.status_code==409 and d.updated_at.isoformat()!=original_post.get('version'):
            # Native naming may intentionally save a duplicate and flag it for review.
            payload=__import__('json').loads(result.content)
            payload['ok']=True;payload['review_required']=d.review_required;payload.pop('error',None)
            return JsonResponse(payload)
        return result
    return call_native(request,route,document_id=uid)
