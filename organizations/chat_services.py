"""Persistence and event delivery shared by HTTP chat uploads and WebSockets."""
import mimetypes
import logging
from pathlib import Path

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import ChatAttachment, ChatConversation, ChatMessage, ChatMembership

MAX_FILE_SIZE = 5 * 1024 * 1024
MAX_MESSAGE_SIZE = 20 * 1024 * 1024
MAX_ATTACHMENTS = 10
logger = logging.getLogger(__name__)
ALLOWED_EXTENSIONS = {
    '.csv', '.doc', '.docx', '.gif', '.jpeg', '.jpg', '.m4a', '.mp3', '.mp4',
    '.ogg', '.pdf', '.png', '.ppt', '.pptx', '.txt', '.wav', '.webm', '.webp',
    '.xls', '.xlsx', '.zip',
}
IMAGE_SIGNATURES = {
    '.gif': lambda value: value.startswith((b'GIF87a', b'GIF89a')),
    '.jpeg': lambda value: value.startswith(b'\xff\xd8\xff'),
    '.jpg': lambda value: value.startswith(b'\xff\xd8\xff'),
    '.png': lambda value: value.startswith(b'\x89PNG\r\n\x1a\n'),
    '.webp': lambda value: value.startswith(b'RIFF') and value[8:12] == b'WEBP',
    '.pdf': lambda value: value.startswith(b'%PDF-'),
}


def validate_attachments(files):
    if len(files) > MAX_ATTACHMENTS:
        raise ValidationError(f'Attach no more than {MAX_ATTACHMENTS} files to one message.')
    total_size = 0
    for upload in files:
        suffix = Path(upload.name).suffix.lower()
        if suffix not in ALLOWED_EXTENSIONS:
            raise ValidationError(f'{upload.name}: This file type is not supported.')
        if not 0 < upload.size <= MAX_FILE_SIZE:
            raise ValidationError(f'{upload.name}: Files must be smaller than 5 MB.')
        total_size += upload.size
        signature = IMAGE_SIGNATURES.get(suffix)
        if signature:
            header = upload.read(16)
            upload.seek(0)
            if not signature(header):
                raise ValidationError(f'{upload.name}: The file content does not match its extension.')
    if total_size > MAX_MESSAGE_SIZE:
        raise ValidationError('The combined attachments must be 20 MB or smaller.')


def attachment_data(attachment):
    return {
        'id': attachment.pk,
        'name': attachment.original_name,
        'size': attachment.size,
        'content_type': attachment.content_type,
        'uploaded_at': attachment.uploaded_at.isoformat(),
    }


def message_data(message):
    sender = message.sender
    return {
        'id': message.pk,
        'conversation_id': message.conversation_id,
        'sender': {
            'id': sender.pk,
            'name': sender.get_full_name() or sender.username,
        },
        'content': message.content,
        'created_at': message.created_at.isoformat(),
        'attachments': [attachment_data(item) for item in message.attachments.all()],
    }


def save_chat_message(conversation_id, sender, content, files=None):
    files = list(files or [])
    cleaned = (content or '').strip()
    if len(cleaned) > 5000:
        raise ValidationError('Messages cannot exceed 5000 characters.')
    if not cleaned and not files:
        raise ValidationError('Write a message or attach a file before sending.')
    validate_attachments(files)

    saved_files = []
    try:
        with transaction.atomic():
            conversation = ChatConversation.objects.select_for_update().filter(
                memberships__user=sender,
            ).get(pk=conversation_id)
            message = ChatMessage.objects.create(
                conversation=conversation,
                sender=sender,
                content=cleaned,
            )
            for upload in files:
                name = Path(upload.name).name[:255]
                attachment = ChatAttachment(
                    message=message,
                    file=upload,
                    original_name=name,
                    size=upload.size,
                    content_type=upload.content_type or mimetypes.guess_type(name)[0] or '',
                )
                saved_files.append(attachment)
                attachment.save()
            conversation.updated_at = timezone.now()
            conversation.save(update_fields=['updated_at'])
            recipients = list(
                ChatMembership.objects.filter(conversation=conversation)
                .exclude(user=sender)
                .values_list('user_id', flat=True)
            )
            payload = message_data(message)
            from .notifications import emit
            emit(conversation.organization, recipients, f'chat-message:{message.pk}', 'chat_message',
                f'{payload["sender"]["name"]} sent a message',
                cleaned or ', '.join(item['name'] for item in payload['attachments']),
                f'/chat?conversation={conversation.pk}', sender.pk)
    except Exception:
        for attachment in saved_files:
            if attachment.file.name and attachment.file._committed:
                attachment.file.delete(save=False)
        raise
    return payload, recipients


async def broadcast_chat_message(payload, recipients):
    layer = get_channel_layer()
    if layer is None:
        logger.error('Chat message %s persisted, but no channel layer is configured.', payload['id'])
        return False
    try:
        await layer.group_send(
            f'chat_conversation_{payload["conversation_id"]}',
            {'type': 'chat_message', 'payload': payload},
        )
        notice = {
            'type': 'chat.notification',
            'conversation_id': payload['conversation_id'],
            'message': payload,
        }
        for user_id in recipients:
            await layer.group_send(
                f'chat_user_{user_id}',
                {'type': 'chat_notification', 'payload': notice},
            )
    except Exception:
        logger.exception(
            'Chat message %s persisted, but live delivery failed for conversation %s.',
            payload['id'],
            payload['conversation_id'],
        )
        return False
    return True


def broadcast_chat_message_sync(payload, recipients):
    return async_to_sync(broadcast_chat_message)(payload, recipients)
