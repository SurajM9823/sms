from django.urls import path

from .chat_consumer import EmployeeChatConsumer

websocket_urlpatterns = [
    path('ws/chat/', EmployeeChatConsumer.as_asgi()),
]
