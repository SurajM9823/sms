from .models import ChatConversation, ChatMembership


def can_access_chat_conversation(scope, conversation):
    return (
        conversation.organization_id == scope.organization.pk
        and ChatMembership.objects.filter(conversation=conversation, user=scope.user).exists()
    )


def visible_chat_conversations(scope):
    rows = ChatConversation.objects.filter(
        organization=scope.organization,
        memberships__user=scope.user,
    ).distinct().order_by('-updated_at', '-pk')
    return [row for row in rows if can_access_chat_conversation(scope, row)]
