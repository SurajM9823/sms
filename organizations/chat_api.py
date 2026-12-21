"""Organization-scoped direct and group employee chat endpoints."""
from pathlib import Path

from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone

from .chat_services import broadcast_chat_message_sync, message_data, save_chat_message
from .chat_access import can_access_chat_conversation, visible_chat_conversations
from .models import ChatAttachment, ChatConversation, ChatMembership, ChatMessage
from .workspace_api import endpoint, body, integer


def available_users(scope):
    employees = scope.employees.filter(
        user__is_active=True,
        user__branch__status='Active',
    ).exclude(user=scope.user).select_related('user__branch').order_by('user__first_name', 'user__last_name', 'pk')
    people = [{
        'id': employee.user_id,
        'name': employee.user.get_full_name() or employee.user.username,
        'branch': employee.user.branch.name,
        'is_owner': False,
    } for employee in employees]
    owner = scope.organization.owner
    if owner.is_active and owner.pk != scope.user.pk and not any(person['id'] == owner.pk for person in people):
        people.insert(0, {
            'id': owner.pk,
            'name': owner.get_full_name() or owner.username,
            'branch': '',
            'is_owner': True,
        })
    return people


def conversation_for(request, pk):
    conversation = get_object_or_404(ChatConversation, pk=pk, organization=request.scope.organization)
    if not can_access_chat_conversation(request.scope, conversation):
        raise Http404
    return conversation


def member_data(user):
    branch_name = user.branch.name if user.branch_id else ''
    return {
        'id': user.pk,
        'name': user.get_full_name() or user.username,
        'branch': branch_name,
    }


def conversation_data(conversation, user):
    memberships = list(
        ChatMembership.objects.filter(conversation=conversation)
        .select_related('user__branch')
        .order_by('joined_at', 'pk')
    )
    own_membership = next(item for item in memberships if item.user_id == user.pk)
    members = [member_data(item.user) for item in memberships]
    if conversation.kind == 'group':
        display_name = conversation.title
    else:
        other = next((item.user for item in memberships if item.user_id != user.pk), None)
        display_name = (other.get_full_name() or other.username) if other else 'Direct chat'
    unread = ChatMessage.objects.filter(conversation=conversation).exclude(sender=user)
    if own_membership.last_read_at:
        unread = unread.filter(created_at__gt=own_membership.last_read_at)
    last_message = conversation.messages.select_related('sender').prefetch_related('attachments').order_by('-pk').first()
    preview = ''
    if last_message:
        attachments = list(last_message.attachments.all())
        preview = last_message.content or (attachments[0].original_name if attachments else 'Attachment')
    return {
        'id': conversation.pk,
        'kind': conversation.kind,
        'title': conversation.title,
        'display_name': display_name,
        'members': members,
        'last_message': preview,
        'last_message_at': last_message.created_at.isoformat() if last_message else None,
        'unread_count': unread.count(),
        'updated_at': conversation.updated_at.isoformat(),
    }


@endpoint(['GET'])
def users(request):
    return JsonResponse({'results': available_users(request.scope)})


@endpoint(['GET', 'POST'])
def conversations(request):
    scope = request.scope
    if request.method == 'GET':
        rows = visible_chat_conversations(scope)
        return JsonResponse({
            'results': [conversation_data(row, request.user) for row in rows[:100]],
        })

    scope.require_permission('manage_chat')
    data = body(request)
    kind = data.get('kind')
    people = {person['id'] for person in available_users(scope)}
    if kind == 'direct':
        target_id = integer(data.get('user_id'), 'user_id')
        if target_id == request.user.pk or target_id not in people:
            raise ValidationError('Choose an active employee you are allowed to chat with.')
        direct_key = ':'.join(str(value) for value in sorted([request.user.pk, target_id]))
        with transaction.atomic():
            conversation, _ = ChatConversation.objects.get_or_create(
                organization=scope.organization,
                direct_key=direct_key,
                defaults={'kind': 'direct', 'created_by': request.user},
            )
            for user_id in (request.user.pk, target_id):
                ChatMembership.objects.get_or_create(
                    conversation=conversation,
                    user_id=user_id,
                    defaults={'added_by': request.user},
                )
    elif kind == 'group':
        title = forms.CharField(max_length=120).clean(data.get('title', ''))
        raw_members = data.get('members')
        if not isinstance(raw_members, list):
            raise ValidationError('Choose group members.')
        member_ids = {integer(value, 'members') for value in raw_members}
        if request.user.pk in member_ids or not member_ids.issubset(people):
            raise ValidationError('Choose only active employees available to your account.')
        member_ids.add(request.user.pk)
        if len(member_ids) < 3:
            raise ValidationError('A group chat needs at least two other members.')
        if len(member_ids) > 30:
            raise ValidationError('A group chat can have at most 30 members.')
        with transaction.atomic():
            conversation = ChatConversation.objects.create(
                organization=scope.organization,
                kind='group',
                title=title,
                created_by=request.user,
            )
            ChatMembership.objects.bulk_create([
                ChatMembership(conversation=conversation, user_id=user_id, added_by=request.user)
                for user_id in member_ids
            ])
    else:
        raise ValidationError('Choose direct or group chat.')
    return JsonResponse(conversation_data(conversation, request.user), status=201)


@endpoint(['GET', 'POST'])
def messages(request, pk):
    conversation = conversation_for(request, pk)
    if request.method == 'GET':
        queryset = ChatMessage.objects.filter(conversation=conversation).select_related('sender').prefetch_related('attachments')
        before = request.GET.get('before')
        if before:
            queryset = queryset.filter(pk__lt=integer(before, 'before'))
        rows = list(queryset.order_by('-pk')[:51])
        has_more = len(rows) > 50
        rows = list(reversed(rows[:50]))
        return JsonResponse({
            'results': [message_data(item) for item in rows],
            'has_more': has_more,
            'next_before': rows[0].pk if rows and has_more else None,
        })

    request.scope.require_permission('manage_chat')
    if request.content_type and request.content_type.startswith('multipart/form-data'):
        content = request.POST.get('content', '')
        files = request.FILES.getlist('files')
    else:
        data = body(request)
        content = forms.CharField(max_length=5000, required=False).clean(data.get('content', ''))
        files = []
    payload, recipients = save_chat_message(conversation.pk, request.user, content, files)
    broadcast_chat_message_sync(payload, recipients)
    return JsonResponse(payload, status=201)


@endpoint(['POST'])
def mark_read(request, pk):
    conversation = conversation_for(request, pk)
    membership = get_object_or_404(ChatMembership, conversation=conversation, user=request.user)
    membership.last_read_at = timezone.now()
    membership.save(update_fields=['last_read_at'])
    from .models import Notification
    Notification.objects.filter(recipient=request.user, organization=request.scope.organization, kind='chat_message',
        url=f'/chat?conversation={conversation.pk}', created_at__lte=membership.last_read_at, read_at__isnull=True).update(read_at=membership.last_read_at)
    return JsonResponse({'conversation_id': conversation.pk, 'last_read_at': membership.last_read_at.isoformat()})


@endpoint(['GET'])
def unread(request):
    total = 0
    for conversation in visible_chat_conversations(request.scope):
        membership = ChatMembership.objects.get(conversation=conversation, user=request.user)
        messages_query = ChatMessage.objects.filter(conversation=membership.conversation).exclude(sender=request.user)
        if membership.last_read_at:
            messages_query = messages_query.filter(created_at__gt=membership.last_read_at)
        total += messages_query.count()
    return JsonResponse({'unread_count': total})


@endpoint(['GET'])
def attachment_download(request, pk, attachment_id):
    message = get_object_or_404(ChatMessage, pk=pk)
    conversation_for(request, message.conversation_id)
    attachment = get_object_or_404(ChatAttachment, pk=attachment_id, message=message)
    try:
        response = FileResponse(
            attachment.file.open('rb'),
            as_attachment=True,
            filename=Path(attachment.original_name).name,
            content_type='application/octet-stream',
        )
    except FileNotFoundError:
        raise ValidationError('This chat file is unavailable. Contact the administrator.')
    response['X-Content-Type-Options'] = 'nosniff'
    response['Content-Security-Policy'] = "default-src 'none'"
    return response
