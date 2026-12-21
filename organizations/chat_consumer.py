import logging

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.core.exceptions import PermissionDenied, ValidationError

from .chat_access import can_access_chat_conversation
from .chat_services import broadcast_chat_message, save_chat_message
from .models import ChatConversation
from .workspace_api import Scope

logger = logging.getLogger(__name__)


class EmployeeChatConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        from urllib.parse import parse_qs
        self.organization_id = parse_qs(self.scope.get('query_string', b'').decode()).get('organization', [None])[0]
        user = self.scope['user']
        if not user.is_authenticated or not await self.has_organization(user):
            await self.close(code=4401)
            return
        self.user_group = f'chat_user_{user.pk}'
        self.conversation_groups = set()
        await self.channel_layer.group_add(self.user_group, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        for group in getattr(self, 'conversation_groups', set()):
            await self.channel_layer.group_discard(group, self.channel_name)
        if hasattr(self, 'user_group'):
            await self.channel_layer.group_discard(self.user_group, self.channel_name)

    async def receive_json(self, content, **kwargs):
        if not isinstance(content, dict):
            await self.send_json({'type': 'chat.error', 'error': 'Send a valid chat event.'})
            return
        action = content.get('type')
        conversation_id = content.get('conversation_id')
        if action == 'ping':
            try:
                await self.channel_layer.send(self.channel_name, {'type': 'chat_pong'})
            except Exception:
                logger.exception('Chat heartbeat could not reach the channel layer for user %s.', self.scope['user'].pk)
                await self.close(code=1011)
            return
        if action in ('join', 'leave'):
            if type(conversation_id) is not int or conversation_id < 1:
                await self.send_json({'type': 'chat.error', 'error': 'Choose a valid conversation.'})
                return
            group = f'chat_conversation_{conversation_id}'
            if action == 'leave':
                if group in self.conversation_groups:
                    await self.channel_layer.group_discard(group, self.channel_name)
                    self.conversation_groups.discard(group)
                return
            if not await self.can_access_conversation(conversation_id):
                await self.send_json({'type': 'chat.error', 'error': 'Conversation not found.'})
                return
            await self.channel_layer.group_add(group, self.channel_name)
            self.conversation_groups.add(group)
            await self.send_json({'type': 'chat.joined', 'conversation_id': conversation_id})
            return
        if action == 'typing':
            if type(conversation_id) is not int or conversation_id < 1:
                await self.send_json({'type': 'chat.error', 'error': 'Choose a valid conversation.'})
                return
            group = f'chat_conversation_{conversation_id}'
            if group not in self.conversation_groups or not await self.can_access_conversation(conversation_id):
                await self.send_json({'type': 'chat.error', 'error': 'Join this conversation before sending typing updates.'})
                return
            active = content.get('active')
            if type(active) is not bool:
                await self.send_json({'type': 'chat.error', 'error': 'Typing state must be true or false.'})
                return
            user = self.scope['user']
            await self.channel_layer.group_send(group, {
                'type': 'chat_typing',
                'conversation_id': conversation_id,
                'user_id': user.pk,
                'user_name': user.get_full_name() or user.username,
                'active': active,
            })
            return
        if action == 'message':
            if type(conversation_id) is not int or conversation_id < 1:
                await self.send_json({'type': 'chat.error', 'error': 'Choose a valid conversation.'})
                return
            group = f'chat_conversation_{conversation_id}'
            if group not in self.conversation_groups or not await self.can_access_conversation(conversation_id):
                await self.send_json({'type': 'chat.error', 'error': 'Join this conversation before sending a message.'})
                return
            text = content.get('content')
            if not isinstance(text, str):
                await self.send_json({'type': 'chat.error', 'error': 'Message content must be text.'})
                return
            try:
                payload, recipients = await database_sync_to_async(save_chat_message)(
                    conversation_id, self.scope['user'], text,
                )
            except ValidationError as error:
                await self.send_json({'type': 'chat.error', 'error': '; '.join(error.messages)})
                return
            delivered = await broadcast_chat_message(payload, recipients)
            if not delivered:
                await self.send_json({'type': 'chat.message', 'message': payload})
            return
        await self.send_json({'type': 'chat.error', 'error': 'Unsupported chat event.'})

    async def chat_message(self, event):
        await self.send_json({'type': 'chat.message', 'message': event['payload']})

    async def chat_typing(self, event):
        if event['user_id'] != self.scope['user'].pk:
            await self.send_json({
                'type': 'chat.typing',
                'conversation_id': event['conversation_id'],
                'user_id': event['user_id'],
                'user_name': event['user_name'],
                'active': event['active'],
            })

    async def chat_pong(self, event):
        await self.send_json({'type': 'chat.pong'})

    async def chat_notification(self, event):
        if not await self.session_active():
            await self.close(code=4401)
            return
        if not await self.session_active(event.get('organization_id')):
            return
        await self.send_json(event['payload'])

    @database_sync_to_async
    def session_active(self, organization_id=None):
        from .models import User
        from django.contrib.sessions.models import Session
        from django.utils import timezone
        session = self.scope.get('session')
        if session is not None and not Session.objects.filter(session_key=session.session_key, expire_date__gt=timezone.now()).exists():
            return False
        user = User.objects.filter(pk=self.scope['user'].pk, is_active=True).select_related('branch__organization').first()
        if not user: return False
        try:
            scope = Scope(user, self.organization_id)
            return organization_id is None or scope.organization.pk == organization_id
        except PermissionDenied:
            return False

    @database_sync_to_async
    def has_organization(self, user):
        try:
            Scope(user, self.organization_id)
            return True
        except PermissionDenied:
            return False

    @database_sync_to_async
    def can_access_conversation(self, conversation_id):
        try:
            scope = Scope(self.scope['user'], self.organization_id)
        except PermissionDenied:
            return False
        conversation = ChatConversation.objects.filter(
            pk=conversation_id,
            organization=scope.organization,
        ).first()
        return conversation is not None and scope.has_permission('manage_chat') and can_access_chat_conversation(scope, conversation)
