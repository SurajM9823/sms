import hashlib
import copy
import json
import uuid
from decimal import Decimal
from django.db import transaction
from django.db.models import F, Q, OuterRef, Subquery
from django.http import JsonResponse, FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django import forms
from .models import CustomForm, CustomFormVersion, CustomFormSubmission, CustomFormAnswer, CustomFormChoice, CustomFormRevision, CustomFormFile, Customer, Inquiry, Project, Sale
from .workspace_api import endpoint, body, integer, InvalidRequest, paginate, dates
from .workspace_exports import export_response
from .custom_form_schema import clean_schema, clean_answers, TYPES, TARGETS, OPTIONS, MULTIPLE, NUMBERS, LAYOUT
from . import work_api


def form_rows(scope): return CustomForm.objects.filter(organization=scope.organization).select_related('published')


def submissions(scope):
    rows = (
        CustomFormSubmission.objects.filter(form__organization=scope.organization, branch__in=scope.branches)
        .select_related("form_version", "branch", "created_by", "updated_by", "form")
        .prefetch_related("files")
    )
    if not scope.has_permission("manage_forms"):
        rows = rows.filter(
            Q(created_by=scope.user) | Q(target_type="work", target_id__in=work_api.rows(scope).values("pk"))
        )
    return rows


def form_data(row, scope, detail=False):
    can_design = scope.has_permission("manage_forms", organization=True)
    result = {
        "id": row.pk,
        "name": row.name if can_design or not row.published else row.published.schema["name"],
        "target": row.target,
        "active": row.active,
        "revision": row.revision,
        "published_version": row.published_id,
        "published_number": row.published.number if row.published else None,
        "field_count": len((row.published.schema if row.published else row.draft).get("fields", [])),
        "updated_at": row.updated_at.isoformat(),
        "can_design": can_design,
        "draft_changes": bool(can_design and row.published and row.draft != row.published.schema),
    }
    if detail:
        result.update(
            schema=row.published.schema if row.published else None,
            draft=row.draft if can_design else None,
            versions=[
                {"id": version.pk, "number": version.number, "published_at": version.published_at.isoformat()}
                for version in row.versions.all()
            ],
        )
    return result


@endpoint(['GET','POST'])
def form_list(request):
    scope=request.scope
    if request.method=='POST':
        scope.require_permission('manage_forms', organization=True);data=body(request)
        schema=clean_schema(data.get('schema',{}))
        row=CustomForm.objects.create(organization=scope.organization,name=schema['name'],target=schema['target'],draft=schema,created_by=request.user)
        return JsonResponse(form_data(row,scope,True),status=201)
    rows=form_rows(scope)
    if request.GET.get('search'): rows=rows.filter(name__icontains=request.GET['search'][:200])
    if request.GET.get('target'): rows=rows.filter(target=request.GET['target'])
    if request.GET.get('available')=='true': rows=rows.filter(active=True,published__isnull=False)
    if request.GET.get('published')=='true': rows=rows.filter(published__isnull=False)
    state=request.GET.get('status')
    if state=='Draft': rows=rows.filter(published__isnull=True,active=True)
    if state=='Published': rows=rows.filter(published__isnull=False,active=True)
    if state=='Archived': rows=rows.filter(active=False)
    response=paginate(request,rows,lambda row:form_data(row,scope))
    content=json.loads(response.content);content.update(types=TYPES,targets=TARGETS,can_design=scope.has_permission('manage_forms', organization=True))
    return JsonResponse(content)


@endpoint(['GET','POST'])
def form_detail(request,pk):
    row=get_object_or_404(form_rows(request.scope),pk=pk)
    if request.method=='GET': return JsonResponse(form_data(row,request.scope,True))
    request.scope.require_permission('manage_forms', organization=True);data=body(request)
    revision=integer(data.get('revision'),'revision',minimum=0)
    action=data.get('action','save')
    if action not in ('save','publish','archive','restore'): raise InvalidRequest('Choose save, publish, archive or restore.')
    schema=clean_schema(data.get('schema',row.draft),publish=action=='publish')
    if row.published_id and schema['target']!=row.target: raise InvalidRequest('A published form cannot change its record type. Create another form.')
    with transaction.atomic():
        if not CustomForm.objects.filter(pk=row.pk,revision=revision).update(revision=F('revision')+1,name=schema['name'],target=schema['target'],draft=schema,
            active=False if action=='archive' else True if action=='restore' else row.active,updated_at=timezone.now()):
            raise InvalidRequest('This form changed. Reload before saving.')
        if action=='publish':
            if not row.active: raise InvalidRequest('Restore the form before publishing.')
            latest=row.versions.order_by('-number').values_list('number',flat=True).first() or 0
            version=CustomFormVersion.objects.create(form=row,number=latest+1,schema=schema,published_by=request.user)
            CustomForm.objects.filter(pk=row.pk).update(published=version)
    return JsonResponse(form_data(form_rows(request.scope).get(pk=row.pk),request.scope,True))


def target_rows(scope,target):
    if target=='customer': return Customer.objects.filter(organization=scope.organization)
    if target=='inquiry': return Inquiry.objects.filter(customer__organization=scope.organization,branch__in=scope.branches).select_related('customer')
    if target=='project': return Project.objects.filter(organization=scope.organization,branch__in=scope.branches).select_related('customer')
    if target=='sale': return Sale.objects.filter(organization=scope.organization,branch__in=scope.branches).select_related('customer')
    if target=='work': return work_api.rows(scope)
    raise InvalidRequest('This form does not link a record.')


def target_label(row,target):
    if target=='customer': return f'{row.name} · {row.mobile}'[:300]
    if target=='inquiry': return f'#{row.pk} · {row.customer.name}'[:300]
    if target=='sale': return f'{row.reference} · {row.customer.name}'[:300]
    if target=='work' and not row.customer_id: return f'{row.title} · Internal task'[:300]
    return f'{row.title if target=="work" else row.name} · {row.customer.name}'[:300]


@endpoint(['GET'])
def record_options(request,pk):
    form=get_object_or_404(form_rows(request.scope),pk=pk)
    rows=target_rows(request.scope,form.target)
    branch=request.GET.get('branch')
    if branch and branch!='all':
        get_object_or_404(request.scope.branches,pk=integer(branch,'branch'))
        if form.target!='customer': rows=rows.filter(branch_id=int(branch))
    if request.GET.get('selected'): rows=rows.filter(pk=integer(request.GET['selected'],'record'))
    search=request.GET.get('search','').strip()[:200]
    if search:
        if form.target=='customer': rows=rows.filter(Q(name__icontains=search)|Q(mobile__icontains=search))
        else:
            field='title' if form.target=='work' else 'reference' if form.target=='sale' else 'requirements' if form.target=='inquiry' else 'name'
            rows=rows.filter(Q(**{field+'__icontains':search})|Q(customer__name__icontains=search)|Q(customer__mobile__icontains=search))
    return paginate(request,rows,lambda row:{'id':row.pk,'name':target_label(row,form.target),'branch_id':row.branch_id})


def file_data(row):
    return {'id':row.pk,'name':row.name,'size':row.size,'content_type':row.content_type,'url':f'/api/workspace/custom-form-files/{row.pk}/?workspace_organization={row.branch.organization_id}'}


def response_data(row, scope, detail=False):
    result = {
        "id": row.pk,
        "form": row.form_version.schema["name"],
        "form_id": row.form_id,
        "version": row.form_version.number,
        "branch": row.branch.name,
        "target": row.target_label,
        "target_id": row.target_id,
        "target_type": row.target_type,
        "created_by": work_api.name(row.created_by),
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
        "revision": row.revision,
        "form_version_id": row.form_version_id,
        "values": row.values,
        "files": [file_data(file) for file in row.files.all()],
        "can_edit": scope.has_permission("manage_forms", row.branch_id) or row.created_by_id == scope.user.pk,
    }
    if detail:
        result.update(
            schema=row.form_version.schema,
            branch_id=row.branch_id,
            history=[
                {
                    "id": h.pk,
                    "values": h.values,
                    "reason": h.reason,
                    "actor": work_api.name(h.actor),
                    "created_at": h.created_at.isoformat(),
                }
                for h in row.history.select_related("actor").order_by("pk")
            ],
        )
        source = (
            target_rows(scope, row.target_type).filter(pk=row.target_id).first()
            if row.target_type != "general"
            else None
        )
        result["target_url"] = (
            (
                f"/customers/{source.pk}"
                if row.target_type == "customer"
                else f"/customers/{source.customer_id}/inquiries"
                if row.target_type == "inquiry"
                else f"/customers/{source.customer_id}/sales"
                if row.target_type == "sale"
                else f"/projects/{source.pk}"
                if row.target_type == "project"
                else f"/work/{source.pk}"
            )
            if source
            else None
        )
    return result


def save_answers(row,values):
    row.answers.all().delete()
    file_names=dict(CustomFormFile.objects.filter(submission=row).values_list('pk','name'))
    for field in row.form_version.schema['fields']:
        key,kind=field['key'],field['type']
        if kind in LAYOUT or values.get(key) is None: continue
        value=values[key];kwargs={}
        if kind in NUMBERS: kwargs['number']=Decimal(value)
        elif kind in ('date','time','datetime'): kwargs[kind]=value
        elif kind in ('boolean','checkbox'): kwargs['boolean']=value
        labels={option['value']:option['label'] for option in field.get('options',[])}
        text=', '.join(file_names.get(pk,'') for pk in value) if kind in ('file','image') else ', '.join(labels.get(v,v) for v in value) if isinstance(value,list) else labels.get(value,str(value))
        answer=CustomFormAnswer.objects.create(submission=row,key=key,text=text,**kwargs)
        if kind in OPTIONS:
            CustomFormChoice.objects.bulk_create([CustomFormChoice(answer=answer,value=choice) for choice in (value if isinstance(value,list) else [value])])


def validate_files(scope,form,branch,version,values,submission=None):
    ids=set()
    for field in version.schema['fields']:
        if field['type'] not in ('file','image'): continue
        for pk in values.get(field['key']) or []:
            file=get_object_or_404(CustomFormFile,pk=pk,form=form,branch=branch)
            if file.submission_id and (not submission or file.submission_id!=submission.pk): raise InvalidRequest('A file belongs to another submission.')
            if not file.submission_id and file.uploaded_by_id!=scope.user.pk: raise InvalidRequest('Upload your own files for this submission.')
            if field['type']=='image' and not file.content_type.startswith('image/'): raise InvalidRequest(f'{field["label"]}: choose an image.')
            ids.add(pk)
    return ids


@endpoint(['GET','POST'])
def response_list(request,pk):
    form=get_object_or_404(form_rows(request.scope),pk=pk)
    if request.method=='GET':
        rows=submissions(request.scope).filter(form=form)
        if request.GET.get('record'): rows=rows.filter(target_id=integer(request.GET['record'],'record'))
        return paginate(request,rows,lambda row:response_data(row,request.scope))
    data=body(request)
    request_id=forms.UUIDField().clean(data.get('request_id'))
    fingerprint=hashlib.sha256(json.dumps(data,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    existing=CustomFormSubmission.objects.filter(form=form,created_by=request.user,request_id=request_id).first()
    if existing:
        if existing.fingerprint!=fingerprint: raise InvalidRequest('This submission reference was already used for different answers.')
        existing=get_object_or_404(submissions(request.scope),pk=existing.pk)
        return JsonResponse(response_data(existing,request.scope,True))
    if not form.active or not form.published_id: raise InvalidRequest('This form is not available for new submissions.')
    version=get_object_or_404(CustomFormVersion,pk=integer(data.get('version'),'form version'),form=form)
    if version.pk!=form.published_id: raise InvalidRequest('A new form version was published. Reload before submitting.')
    branch=get_object_or_404(request.scope.branches.filter(status='Active'),pk=integer(data.get('branch'),'branch'))
    record=None
    if form.target!='general':
        record=get_object_or_404(target_rows(request.scope,form.target),pk=integer(data.get('record'),'record'))
        if form.target!='customer' and record.branch_id!=branch.pk: raise InvalidRequest('Choose the record branch.')
    elif data.get('record'): raise InvalidRequest('This form does not link a record.')
    values=clean_answers(version.schema,data.get('values'))
    file_ids=validate_files(request.scope,form,branch,version,values)
    with transaction.atomic():
        row=CustomFormSubmission.objects.create(form=form,form_version=version,branch=branch,target_type=form.target,
            target_id=record.pk if record else None,target_label=target_label(record,form.target) if record else '',
            values=values,request_id=request_id,fingerprint=fingerprint,created_by=request.user,updated_by=request.user)
        if CustomFormFile.objects.filter(pk__in=file_ids,submission__isnull=True).update(submission=row)!=len(file_ids):
            raise InvalidRequest('A selected file was already used. Reload before saving.')
        save_answers(row,values)
        CustomFormRevision.objects.create(submission=row,values=values,actor=request.user)
    return JsonResponse(response_data(submissions(request.scope).get(pk=row.pk),request.scope,True),status=201)


@endpoint(["GET", "POST"])
def response_detail(request, pk):
    row = get_object_or_404(submissions(request.scope), pk=pk)
    if request.method == "GET":
        return JsonResponse(response_data(row, request.scope, True))
    if not (request.scope.has_permission("manage_forms", row.branch_id) or row.created_by_id == request.user.pk):
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied
    data = body(request)
    revision = integer(data.get("revision"), "revision", minimum=0)
    reason = forms.CharField(max_length=1000).clean(data.get("reason"))
    values = clean_answers(row.form_version.schema, data.get("values"))
    file_ids = validate_files(request.scope, row.form, row.branch, row.form_version, values, row)
    with transaction.atomic():
        if not CustomFormSubmission.objects.filter(pk=row.pk, revision=revision).update(
            values=values,
            revision=F("revision") + 1,
            updated_by=request.user,
            updated_at=timezone.now(),
        ):
            raise InvalidRequest("This submission changed. Reload before saving.")
        if CustomFormFile.objects.filter(Q(submission__isnull=True) | Q(submission=row), pk__in=file_ids).update(
            submission=row
        ) != len(file_ids):
            raise InvalidRequest("A selected file was already used. Reload before saving.")
        save_answers(row, values)
        CustomFormRevision.objects.create(submission=row, values=values, reason=reason, actor=request.user)
    return JsonResponse(response_data(submissions(request.scope).get(pk=row.pk), request.scope, True))


@endpoint(['POST'])
def upload(request,pk):
    from .document_api import _validate_upload
    form=get_object_or_404(form_rows(request.scope),pk=pk)
    if not form.active: raise InvalidRequest('This form is archived.')
    version=get_object_or_404(form.versions,pk=integer(request.POST.get('version') or form.published_id,'form version'))
    field=next((field for field in version.schema['fields'] if field['key']==request.POST.get('field') and field['type'] in ('file','image')),None)
    if not field: raise InvalidRequest('Choose a file or image field.')
    branch=get_object_or_404(request.scope.branches.filter(status='Active'),pk=integer(request.POST.get('branch'),'branch'))
    uploads=request.FILES.getlist('files')
    if not uploads or len(uploads)>10 or sum(file.size for file in uploads)>24*1024*1024: raise InvalidRequest('Upload up to 10 files and 24 MB per request.')
    files=[_validate_upload(file) for file in uploads]
    if len(files)>field['max_files'] or field['type']=='image' and any(not file['content_type'].startswith('image/') for file in files):
        raise InvalidRequest('Choose valid files for this field.')
    saved=[]
    try:
        with transaction.atomic():
            for item in files:
                file=CustomFormFile(form=form,branch=branch,uploaded_by=request.user,file=item['upload'],name=item['name'],size=item['size'],content_type=item['content_type'])
                saved.append(file)
                file.save()
    except Exception:
        for file in saved:
            if file.file.name and file.file._committed:file.file.delete(save=False)
        raise
    return JsonResponse({'results':[file_data(file) for file in saved]},status=201)


@endpoint(['GET'])
def download(request,pk):
    file=get_object_or_404(CustomFormFile.objects.select_related('form'),pk=pk,form__organization=request.scope.organization,branch__in=request.scope.branches)
    if file.submission_id: get_object_or_404(submissions(request.scope),pk=file.submission_id)
    elif file.uploaded_by_id!=request.user.pk: raise Http404
    try: handle=file.file.open('rb')
    except FileNotFoundError: raise InvalidRequest('This file is unavailable.')
    preview=request.GET.get('preview')=='1' and file.content_type in ('image/jpeg','image/png','image/webp','image/avif')
    response=FileResponse(handle,as_attachment=not preview,filename=file.name,content_type=file.content_type if preview else 'application/octet-stream')
    response['X-Content-Type-Options']='nosniff';response['Content-Security-Policy']="default-src 'none'"
    return response


def selected_version(form,request):
    version=request.GET.get('version')
    if version: return get_object_or_404(form.versions,pk=integer(version,'form version'))
    if not form.published_id: raise InvalidRequest('Publish a form before opening its report.')
    return form.published


def report_filters(request,rows,schema):
    fields={field['key']:field for field in schema['fields'] if field['filterable']}
    try: filters=json.loads(request.GET.get('filters','[]'))
    except ValueError: raise InvalidRequest('Invalid report filters.')
    if not isinstance(filters,list) or len(filters)>30: raise InvalidRequest('Use up to 30 field filters.')
    for item in filters:
        if not isinstance(item,dict) or item.get('key') not in fields: raise InvalidRequest('This field cannot be filtered.')
        key=item['key'];field=fields[key];op=item.get('op','eq');value=item.get('value');kind=field['type']
        if op in ('empty','notempty'):
            present=CustomFormAnswer.objects.filter(key=key).values('submission_id')
            rows=rows.exclude(pk__in=present) if op=='empty' else rows.filter(pk__in=present)
            continue
        if op not in ('eq','contains','gte','lte'): raise InvalidRequest('Invalid filter operator.')
        lookup={'answers__key':key}
        if kind in OPTIONS:
            if op!='eq' or value not in [option['value'] for option in field['options']]: raise InvalidRequest('Choose a valid selection filter.')
            lookup['answers__choices__value']=value
        elif kind in NUMBERS|{'date','time','datetime'}:
            if op=='contains': raise InvalidRequest('Use equals, minimum or maximum.')
            cleaned=forms.DecimalField(max_digits=24,decimal_places=8).clean(value) if kind in NUMBERS else {'date':forms.DateField(),'time':forms.TimeField(),'datetime':forms.DateTimeField()}[kind].clean(value)
            column='number' if kind in NUMBERS else kind
            lookup[f'answers__{column}__'+{'eq':'exact','gte':'gte','lte':'lte'}[op]]=cleaned
        elif kind in ('boolean','checkbox'):
            if op!='eq' or type(value) is not bool: raise InvalidRequest('Choose Yes or No.')
            lookup['answers__boolean']=value
        else:
            if op not in ('eq','contains') or not isinstance(value,str) or len(value)>10000: raise InvalidRequest('Invalid text filter.')
            lookup['answers__text__'+('icontains' if op=='contains' else 'exact')]=value
        rows=rows.filter(**lookup)
    sort=request.GET.get('sort','-created_at')
    reverse=sort.startswith('-');key=sort.lstrip('-')
    if key in ('created_at','updated_at','id'):
        rows=rows.order_by(sort,'-pk')
    else:
        field=next((field for field in schema['fields'] if field['key']==key and field['sortable']),None)
        if not field: raise InvalidRequest('This field cannot be sorted.')
        kind=field['type'];column='number' if kind in NUMBERS else kind if kind in ('date','time','datetime') else 'boolean' if kind in ('boolean','checkbox') else 'text'
        value=CustomFormAnswer.objects.filter(submission_id=OuterRef('pk'),key=key).values(column)[:1]
        rows=rows.annotate(sort_value=Subquery(value)).order_by(F('sort_value').desc(nulls_last=True) if reverse else F('sort_value').asc(nulls_last=True),'-pk')
    return rows.distinct()


@endpoint(['GET','POST'])
def report(request,pk):
    form=get_object_or_404(form_rows(request.scope),pk=pk)
    if request.method=='POST':
        request.scope.require_permission('manage_forms', organization=True);data=body(request)
        version=get_object_or_404(form.versions,pk=integer(data.get('version'),'form version'))
        revision=integer(data.get('revision'),'report revision',minimum=0)
        settings=data.get('settings')
        if not isinstance(settings,dict) or len(settings)>100: raise InvalidRequest('Provide field report settings.')
        fields={field['key']:field for field in version.schema['fields']}
        clean={}
        for key,flags in settings.items():
            if key not in fields or not isinstance(flags,dict) or set(flags)-{'report_column','filterable','sortable'}: raise InvalidRequest('Invalid field report setting.')
            if any(type(value) is not bool for value in flags.values()): raise InvalidRequest('Invalid field report flag.')
            if fields[key]['type'] in LAYOUT and any(flags.values()) or fields[key]['type'] in MULTIPLE and flags.get('sortable'):
                raise InvalidRequest('This field does not support the selected reporting option.')
            clean[key]=flags
        if not CustomFormVersion.objects.filter(pk=version.pk,report_revision=revision).update(report_settings=clean,report_revision=F('report_revision')+1):
            raise InvalidRequest('Report settings changed. Reload before saving.')
        return JsonResponse({'saved':True,'revision':revision+1})
    version=selected_version(form,request)
    schema=copy.deepcopy(version.schema)
    for field in schema['fields']:field.update(version.report_settings.get(field['key'],{}))
    rows=submissions(request.scope).filter(form=form,form_version=version)
    total_submissions=rows.count()
    authors=[{'id':item['created_by_id'],'name':(' '.join(filter(None,[item['created_by__first_name'],item['created_by__last_name']])) or item['created_by__username'])}
        for item in rows.exclude(created_by__isnull=True).order_by('created_by__username').values('created_by_id','created_by__first_name','created_by__last_name','created_by__username').distinct()]
    if request.GET.get('branch') not in (None,'','all'): rows=rows.filter(branch_id=integer(request.GET['branch'],'branch'))
    if request.GET.get('record'): rows=rows.filter(target_id=integer(request.GET['record'],'record'))
    if request.GET.get('author') not in (None,'','all'): rows=rows.filter(created_by_id=integer(request.GET['author'],'author'))
    rows=dates(request,rows,'created_at__date')
    search=request.GET.get('search','').strip()[:200]
    if search: rows=rows.filter(Q(target_label__icontains=search)|Q(created_by__username__icontains=search)|Q(answers__text__icontains=search)).distinct()
    rows=report_filters(request,rows,schema)
    report_fields=[field for field in schema['fields'] if field['report_column']]
    selected=request.GET.get('columns')
    if selected is not None:
        keys=selected.split(',') if selected else []
        if set(keys)-{field['key'] for field in report_fields}: raise InvalidRequest('Choose enabled report columns.')
        report_fields=[field for field in report_fields if field['key'] in keys]
    columns=[{'key':key,'label':label} for key,label in [('created_at','Submitted'),('created_by','Submitted by'),('branch','Branch'),('target','Linked record')]]+ [{'key':field['key'],'label':field['label']} for field in report_fields]
    def serialize(row):
        result=response_data(row,request.scope)
        result.update({answer.key:answer.text for answer in row.answers.all()})
        for field in schema['fields']:
            if field['type'] in ('boolean','checkbox') and row.values.get(field['key']) is not None: result[field['key']]='Yes' if row.values[field['key']] else 'No'
        return result
    rows=rows.prefetch_related('answers')
    if request.GET.get('format'):
        if request.GET['format'] not in ('csv','xlsx','print'): raise InvalidRequest('Choose Excel, CSV or print.')
        return export_response(request,version.schema['name']+' report',[column['label'] for column in columns],
            ([item.get(column['key'],'') for column in columns] for item in (serialize(row) for row in rows)))
    response=paginate(request,rows,serialize);content=json.loads(response.content)
    content.update(columns=columns,schema=schema,version=version.pk,version_number=version.number,report_revision=version.report_revision,can_configure=request.scope.has_permission('manage_forms', organization=True),
        authors=authors,summary={'total_submissions':total_submissions,'matching_submissions':content['count']},
        versions=[{'id':v.pk,'number':v.number} for v in form.versions.all()])
    return JsonResponse(content)
