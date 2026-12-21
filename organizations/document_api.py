"""Private, branch-scoped office document library."""
import hashlib
import zipfile
from pathlib import Path

from django import forms
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404

from .models import Customer, DocumentFolder, OfficeDocument, Project
from .workspace_api import InvalidRequest, body, endpoint, integer

MAX_FILE_SIZE = 20 * 1024 * 1024
MAX_UPLOAD_SIZE = 24 * 1024 * 1024
MAX_FILES = 20
MIME_TYPES = {
    '.pdf': 'application/pdf',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
    '.avif': 'image/avif',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    '.txt': 'text/plain',
    '.csv': 'text/csv',
    '.dxf': 'application/dxf',
    '.dwg': 'application/acad',
}
OOXML_CONTENT = {
    '.docx': 'word/document.xml',
    '.xlsx': 'xl/workbook.xml',
    '.pptx': 'ppt/presentation.xml',
}
PREVIEW_TYPES = {'.pdf', '.jpg', '.jpeg', '.png', '.webp', '.avif'}


def _safe_name(value, label='name', maximum=255):
    if not isinstance(value, str):
        raise InvalidRequest(f'Provide a valid {label}.')
    name = value.replace('\\', '/').rsplit('/', 1)[-1].strip()
    if not name or name in ('.', '..') or len(name) > maximum or '\x00' in name:
        raise InvalidRequest(f'Provide a valid {label}.')
    return name


def _folder_queryset(scope, branches=None):
    return DocumentFolder.objects.filter(
        organization=scope.organization,
        branch__in=branches if branches is not None else scope.branches,
    ).select_related('branch', 'parent', 'customer', 'project', 'created_by')


def _document_queryset(scope, branches=None):
    return OfficeDocument.objects.filter(
        organization=scope.organization,
        branch__in=branches if branches is not None else scope.branches,
    ).select_related('branch', 'folder', 'uploaded_by', 'folder__customer', 'folder__project')


def _selected_branch(scope, requested=None):
    if requested in (None, ''):
        requested = scope.branch_id
    if requested == 'all':
        if not scope.owner:
            requested = scope.branch_id
        else:
            raise InvalidRequest('Select one branch for this document.')
    branch_id = integer(requested, 'branch')
    return get_object_or_404(scope.branches.filter(status='Active'), pk=branch_id)


def _can_manage(scope, user_id, branch_id):
    return scope.has_permission("manage_documents", branch_id) or user_id == scope.user.pk


def _folder_data(folder, scope):
    return {
        'id': folder.pk,
        'name': folder.name,
        'parent_id': folder.parent_id,
        'branch': {'id': folder.branch_id, 'name': folder.branch.name},
        'customer': {'id': folder.customer_id, 'name': folder.customer.name} if folder.customer_id else None,
        'project': {'id': folder.project_id, 'name': folder.project.name} if folder.project_id else None,
        'created_by': folder.created_by.get_full_name() or folder.created_by.username if folder.created_by else 'Former user',
        'created_at': folder.created_at.isoformat(),
        'can_manage': _can_manage(scope, folder.created_by_id, folder.branch_id),
    }


def _folder_path(folder):
    path = []
    current = folder
    while current is not None:
        path.append({'id': current.pk, 'name': current.name})
        current = current.parent
    return list(reversed(path))


def _document_data(document, scope):
    folder = document.folder
    suffix = Path(document.original_name).suffix.lower()
    return {
        'id': document.pk,
        'name': document.original_name,
        'category': document.category,
        'size': document.size,
        'content_type': document.content_type,
        'previewable': suffix in PREVIEW_TYPES,
        'created_at': document.created_at.isoformat(),
        'uploaded_by': document.uploaded_by.get_full_name() or document.uploaded_by.username if document.uploaded_by else 'Former user',
        'branch': {'id': document.branch_id, 'name': document.branch.name},
        'folder': {'id': folder.pk, 'name': folder.name} if folder else None,
        'folder_path': _folder_path(folder) if folder else [],
        'customer': {'id': folder.customer_id, 'name': folder.customer.name} if folder and folder.customer_id else None,
        'project': {'id': folder.project_id, 'name': folder.project.name} if folder and folder.project_id else None,
        'can_manage': _can_manage(scope, document.uploaded_by_id, document.branch_id),
    }


@endpoint(['GET'])
def catalog(request):
    scope = request.scope
    return JsonResponse({
        'branches': list(scope.branches.order_by('name', 'pk').values('id', 'name', 'status')),
        'customers': list(Customer.objects.filter(
            organization=scope.organization, branch__in=scope.branches,
            branch__status='Active', status='Active',
        ).order_by('name', 'pk').values('id', 'name', 'branch_id')),
        'projects': list(Project.objects.filter(
            organization=scope.organization, branch__in=scope.branches, branch__status='Active',
        ).select_related('customer').order_by('name', 'pk').values(
            'id', 'name', 'branch_id', 'customer_id', 'customer__name',
        )),
    })


@endpoint(['GET', 'POST'])
def documents(request):
    scope = request.scope
    if request.method == 'POST':
        return create_folder(request)

    branches = scope.branches
    branch_filter = request.GET.get('branch', 'all' if scope.owner or scope.branches.count() != 1 else str(scope.branch_id))
    if branch_filter != 'all':
        branches = branches.filter(pk=integer(branch_filter, 'branch'))
        if not branches.exists():
            raise InvalidRequest('Choose a branch you can access.')

    folder = None
    folder_id = request.GET.get('folder')
    if folder_id:
        folder = get_object_or_404(_folder_queryset(scope, branches), pk=integer(folder_id, 'folder'))

    search = request.GET.get('search', '').strip()
    folders = _folder_queryset(scope, branches)
    rows = _document_queryset(scope, branches)
    if search:
        folders = folders.filter(
            Q(name__icontains=search) |
            Q(customer__name__icontains=search) |
            Q(project__name__icontains=search),
        )
        rows = rows.filter(
            Q(original_name__icontains=search) |
            Q(folder__name__icontains=search) |
            Q(folder__customer__name__icontains=search) |
            Q(folder__project__name__icontains=search),
        )
    else:
        folders = folders.filter(parent=folder)
        rows = rows.filter(folder=folder)
    category = request.GET.get('category')
    if category and category != 'all':
        if category not in dict(OfficeDocument.CATEGORIES):
            raise InvalidRequest('Choose a valid document category.')
        rows = rows.filter(category=category)

    size = integer(request.GET.get('page_size', 30), 'page size', maximum=100)
    number = integer(request.GET.get('page', 1), 'page')
    page = Paginator(rows.order_by('-created_at', '-pk'), size).get_page(number)
    breadcrumbs = _folder_path(folder) if folder else []
    return JsonResponse({
        'current_folder': _folder_data(folder, scope) if folder else None,
        'breadcrumbs': breadcrumbs,
        'folders': [_folder_data(row, scope) for row in folders.order_by('name', 'pk')],
        'documents': [_document_data(row, scope) for row in page],
        'count': page.paginator.count,
        'page': page.number,
        'page_size': size,
        'total_pages': page.paginator.num_pages,
        'branches': list(scope.branches.order_by('name', 'pk').values('id', 'name', 'status')),
    })


def create_folder(request):
    scope = request.scope
    data = body(request)
    name = forms.CharField(max_length=120).clean(data.get('name', ''))
    if '/' in name or '\\' in name:
        raise InvalidRequest('Folder names cannot contain path separators.')

    parent = None
    parent_id = data.get('parent')
    if parent_id not in (None, ''):
        parent = get_object_or_404(_folder_queryset(scope), pk=integer(parent_id, 'parent folder'))

    supplied_project = data.get('project')
    supplied_customer = data.get('customer')
    project = None
    customer = None
    if supplied_project not in (None, ''):
        project = get_object_or_404(Project.objects.filter(
            organization=scope.organization, branch__in=scope.branches,
        ).select_related('customer', 'branch'), pk=integer(supplied_project, 'project'))
        customer = project.customer
    if supplied_customer not in (None, ''):
        selected_customer = get_object_or_404(Customer.objects.filter(
            organization=scope.organization, branch__in=scope.branches,
        ).select_related('branch'), pk=integer(supplied_customer, 'customer'))
        if customer and selected_customer.pk != customer.pk:
            raise InvalidRequest('The selected project does not belong to this customer.')
        customer = selected_customer

    if parent:
        if project and project.pk != parent.project_id:
            raise InvalidRequest('A nested folder must keep its parent folder’s project.')
        if customer and customer.pk != parent.customer_id:
            raise InvalidRequest('A nested folder must keep its parent folder’s customer.')
        project = parent.project
        customer = parent.customer
        branch = parent.branch
        requested_branch = data.get('branch')
        if requested_branch not in (None, '', 'all') and integer(requested_branch, 'branch') != branch.pk:
            raise InvalidRequest('A nested folder must stay in its parent folder’s branch.')
    elif project:
        branch = project.branch
    elif customer:
        branch = customer.branch
    else:
        branch = _selected_branch(scope, data.get('branch'))

    if not scope.branches.filter(pk=branch.pk).exists():
        raise InvalidRequest('Choose a branch you can access.')
    scope.require_permission('manage_documents', branch.pk)
    if branch.status != 'Active':
        raise InvalidRequest('Choose an active branch.')
    if project and project.branch_id != branch.pk:
        raise InvalidRequest('Project and folder must belong to the same branch.')
    if customer and customer.branch_id != branch.pk:
        raise InvalidRequest('Customer and folder must belong to the same branch.')
    if _folder_queryset(scope).filter(branch=branch, parent=parent, name__iexact=name).exists():
        raise InvalidRequest('A folder with this name already exists here.')

    try:
        folder = DocumentFolder.objects.create(
            organization=scope.organization,
            branch=branch,
            parent=parent,
            customer=customer,
            project=project,
            name=name,
            created_by=request.user,
        )
    except IntegrityError:
        raise InvalidRequest('A folder with this name already exists here.')
    return JsonResponse(_folder_data(folder, scope), status=201)


@endpoint(['PATCH', 'DELETE'])
def folder_detail(request, pk):
    scope = request.scope
    folder = get_object_or_404(_folder_queryset(scope), pk=pk)
    if not _can_manage(scope, folder.created_by_id, folder.branch_id):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied

    if request.method == 'PATCH':
        data = body(request)
        name = forms.CharField(max_length=120).clean(data.get('name', ''))
        if '/' in name or '\\' in name:
            raise InvalidRequest('Folder names cannot contain path separators.')
        if _folder_queryset(scope).filter(
            branch=folder.branch, parent=folder.parent, name__iexact=name,
        ).exclude(pk=folder.pk).exists():
            raise InvalidRequest('A folder with this name already exists here.')
        folder.name = name
        folder.save(update_fields=['name', 'updated_at'])
        return JsonResponse(_folder_data(folder, scope))

    if folder.children.exists() or folder.documents.exists():
        raise InvalidRequest('Move or remove the folder contents before deleting this folder.')
    folder.delete()
    return JsonResponse({'deleted': True})


def _validate_upload(upload):
    if not 0 < upload.size <= MAX_FILE_SIZE:
        raise InvalidRequest('Each file must be 20 MB or smaller.')
    suffix = Path(upload.name).suffix.lower()
    if suffix not in MIME_TYPES:
        raise InvalidRequest('Use PDF, image, Office, text, CSV, DXF or DWG files.')
    header = upload.read(16)
    upload.seek(0)
    valid = {
        '.pdf': header.startswith(b'%PDF-'),
        '.png': header.startswith(b'\x89PNG\r\n\x1a\n'),
        '.jpg': header.startswith(b'\xff\xd8\xff'),
        '.jpeg': header.startswith(b'\xff\xd8\xff'),
        '.webp': header.startswith(b'RIFF') and header[8:12] == b'WEBP',
        '.avif': header[4:8] == b'ftyp',
        '.docx': False,
        '.xlsx': False,
        '.pptx': False,
        '.txt': b'\x00' not in header,
        '.csv': b'\x00' not in header,
        '.dxf': b'\x00' not in header,
        '.dwg': header.startswith(b'AC10'),
    }.get(suffix, False)
    if suffix in OOXML_CONTENT:
        try:
            with zipfile.ZipFile(upload) as archive:
                valid = OOXML_CONTENT[suffix] in archive.namelist()
        except (OSError, zipfile.BadZipFile):
            valid = False
        finally:
            upload.seek(0)
    if not valid:
        raise InvalidRequest(f'{upload.name} is not a valid {suffix[1:].upper()} file.')

    from .document_images import optimize_document_image
    upload = optimize_document_image(upload)
    suffix = Path(upload.name).suffix.lower()
    if upload.size > MAX_FILE_SIZE:
        raise InvalidRequest('The optimized image exceeds the 20 MB file limit.')

    digest = hashlib.sha256()
    for chunk in upload.chunks():
        digest.update(chunk)
    upload.seek(0)
    name = _safe_name(upload.name)
    return {
        'upload': upload,
        'name': name,
        'size': upload.size,
        'content_type': MIME_TYPES[suffix],
        'sha256': digest.hexdigest(),
    }


@endpoint(['POST'])
def upload_files(request):
    scope = request.scope
    uploads = request.FILES.getlist('files') or request.FILES.getlist('file')
    if not uploads:
        raise InvalidRequest('Choose one or more files to upload.')
    if len(uploads) > MAX_FILES:
        raise InvalidRequest(f'Upload no more than {MAX_FILES} files at a time.')
    if sum(upload.size for upload in uploads) > MAX_UPLOAD_SIZE:
        raise InvalidRequest('The combined upload must be 24 MB or smaller.')
    clean_files = [_validate_upload(upload) for upload in uploads]
    category = forms.ChoiceField(choices=OfficeDocument.CATEGORIES).clean(request.POST.get('category', 'Other'))

    folder = None
    folder_id = request.POST.get('folder')
    if folder_id:
        folder = get_object_or_404(_folder_queryset(scope), pk=integer(folder_id, 'folder'))
        branch = folder.branch
        if branch.status != 'Active':
            raise InvalidRequest('Documents cannot be uploaded to an inactive branch.')
        requested_branch = request.POST.get('branch')
        if requested_branch and requested_branch not in ('all', str(branch.pk)):
            raise InvalidRequest('The selected folder belongs to a different branch.')
    else:
        branch = _selected_branch(scope, request.POST.get('branch'))

    scope.require_permission('manage_documents', branch.pk)

    records = []
    try:
        with transaction.atomic():
            for item in clean_files:
                record = OfficeDocument(
                    organization=scope.organization,
                    branch=branch,
                    folder=folder,
                    file=item['upload'],
                    original_name=item['name'],
                    category=category,
                    content_type=item['content_type'],
                    size=item['size'],
                    sha256=item['sha256'],
                    uploaded_by=request.user,
                )
                record.save()
                records.append(record)
    except Exception:
        for record in records:
            if record.file.name and record.file._committed:
                record.file.delete(save=False)
        raise
    return JsonResponse({'results': [_document_data(record, scope) for record in records]}, status=201)


@endpoint(['GET', 'PATCH', 'DELETE'])
def file_detail(request, pk):
    scope = request.scope
    document = get_object_or_404(_document_queryset(scope), pk=pk)
    if request.method == 'GET':
        suffix = Path(document.original_name).suffix.lower()
        preview = request.GET.get('preview') == '1' and suffix in PREVIEW_TYPES
        try:
            response = FileResponse(
                document.file.open('rb'),
                as_attachment=not preview,
                filename=document.original_name,
                content_type=document.content_type if preview else 'application/octet-stream',
            )
        except FileNotFoundError:
            raise InvalidRequest('This file is unavailable. Contact the administrator.')
        response['X-Content-Type-Options'] = 'nosniff'
        response['Content-Security-Policy'] = "default-src 'none'; frame-ancestors 'self'"
        return response

    if not _can_manage(scope, document.uploaded_by_id, document.branch_id):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied

    if request.method == 'PATCH':
        data = body(request)
        name = _safe_name(data.get('name'), 'file name')
        if Path(name).suffix.lower() != Path(document.original_name).suffix.lower():
            raise InvalidRequest('Keep the file extension when renaming.')
        if OfficeDocument.objects.filter(branch=document.branch, folder=document.folder, original_name__iexact=name).exclude(pk=document.pk).exists():
            raise InvalidRequest('A file with this name already exists in this folder.')
        document.original_name = name
        document.save(update_fields=['original_name'])
        return JsonResponse(_document_data(document, scope))

    file_field = document.file
    document.delete()
    file_field.delete(save=False)
    return JsonResponse({'deleted': True})


@endpoint(['POST'])
def transfer(request):
    """Copy or move selected documents/folder trees without overwriting files."""
    from django.core.exceptions import PermissionDenied
    from django.core.files import File
    scope = request.scope
    data = body(request)
    action = data.get('action')
    if action not in ('copy', 'move'):
        raise InvalidRequest('Choose copy or move.')
    items = data.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise InvalidRequest('Select between 1 and 100 files or folders.')
    stored = []
    try:
        with transaction.atomic():
            destination = None
            if data.get('folder') not in (None, ''):
                destination = get_object_or_404(_folder_queryset(scope), pk=integer(data['folder'], 'destination folder'))
                branch = destination.branch
            else:
                branch = _selected_branch(scope, data.get('branch'))
            if branch.status != 'Active':
                raise InvalidRequest('Choose an active destination branch.')
            selected_folders, selected_files = {}, {}
            for item in items:
                if not isinstance(item, dict) or item.get('kind') not in ('folder', 'file'):
                    raise InvalidRequest('Choose valid files or folders.')
                pk = integer(item.get('id'), 'item')
                if item['kind'] == 'folder':
                    selected_folders[pk] = get_object_or_404(_folder_queryset(scope), pk=pk)
                else:
                    selected_files[pk] = get_object_or_404(_document_queryset(scope), pk=pk)
            def ancestor_selected(folder):
                while folder:
                    if folder.pk in selected_folders:
                        return True
                    folder = folder.parent
                return False
            if ancestor_selected(destination):
                raise InvalidRequest('A folder cannot be copied or moved into itself or its subfolders.')
            roots = [folder for folder in selected_folders.values() if not ancestor_selected(folder.parent)]
            files = [file for file in selected_files.values() if not ancestor_selected(file.folder)]
            def require_manage(folder):
                if not _can_manage(scope, folder.created_by_id, folder.branch_id):
                    raise PermissionDenied
                for file in folder.documents.all():
                    if not _can_manage(scope, file.uploaded_by_id, file.branch_id):
                        raise PermissionDenied
                for child in folder.children.all():
                    require_manage(child)
            if action == 'move':
                for folder in roots:
                    require_manage(folder)
                for file in files:
                    if not _can_manage(scope, file.uploaded_by_id, file.branch_id):
                        raise PermissionDenied
            def unique_name(name, folder, is_folder, exclude=None):
                query = DocumentFolder.objects.filter(organization=scope.organization, branch=branch, parent=folder) if is_folder else OfficeDocument.objects.filter(organization=scope.organization, branch=branch, folder=folder)
                field = 'name' if is_folder else 'original_name'
                if exclude:
                    query = query.exclude(pk=exclude)
                candidate, index = name, 1
                maximum = 120 if is_folder else 255
                while query.filter(**{field+'__iexact': candidate}).exists():
                    if action == 'move':
                        raise InvalidRequest('A file or folder named '+name+' already exists at the destination. Rename it first.')
                    suffix = '' if is_folder else Path(name).suffix
                    stem = name if is_folder else name[:-len(suffix)] if suffix else name
                    ending = ' (copy'+(' '+str(index) if index > 1 else '')+')'+suffix
                    candidate = stem[:maximum-len(ending)]+ending
                    index += 1
                return candidate
            def transfer_file(source, folder):
                if action == 'move' and source.folder_id == (folder.pk if folder else None) and source.branch_id == branch.pk:
                    return
                name = unique_name(source.original_name, folder, False, source.pk if action == 'move' else None)
                if action == 'move':
                    source.folder, source.branch, source.original_name = folder, branch, name
                    source.save(update_fields=['folder', 'branch', 'original_name'])
                else:
                    copied = OfficeDocument(organization=scope.organization, branch=branch, folder=folder, original_name=name,
                        category=source.category, content_type=source.content_type, size=source.size, sha256=source.sha256, uploaded_by=request.user)
                    with source.file.open('rb') as original:
                        copied.file.save(name, File(original), save=False)
                    stored.append(copied.file)
                    copied.save()
            def transfer_folder(source, parent, customer, project):
                children, contents = list(source.children.all()), list(source.documents.all())
                name = unique_name(source.name, parent, True, source.pk if action == 'move' else None)
                if action == 'copy':
                    target = DocumentFolder.objects.create(organization=scope.organization, branch=branch, parent=parent,
                        customer=customer, project=project, name=name, created_by=request.user)
                else:
                    target = source
                    target.parent, target.branch, target.customer, target.project, target.name = parent, branch, customer, project, name
                    target.save(update_fields=['parent', 'branch', 'customer', 'project', 'name', 'updated_at'])
                for file in contents:
                    transfer_file(file, target)
                for child in children:
                    transfer_folder(child, target, customer, project)
            for folder in roots:
                customer = destination.customer if destination else folder.customer if folder.branch_id == branch.pk else None
                project = destination.project if destination else folder.project if folder.branch_id == branch.pk else None
                transfer_folder(folder, destination, customer, project)
            for file in files:
                transfer_file(file, destination)
    except Exception:
        for file in stored:
            file.delete(save=False)
        raise
    return JsonResponse({'action': action, 'count': len(roots)+len(files)})
