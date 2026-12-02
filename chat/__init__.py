"""Simple module-level interface for DeepSeek web chat.

Quick use::

    import chat

    chat_id = chat.create()
    print(chat.chat("你好", chat_id))
    chat.delete(chat_id)
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .client import ChatClient, ChatResult, DeltaCallback, PhaseCallback
from .exceptions import AuthenticationError, ChatError, PowError, RateLimitError

__all__ = [
    "ChatClient",
    "ChatResult",
    "ChatError",
    "AuthenticationError",
    "PowError",
    "RateLimitError",
    "configure",
    "create",
    "chat",
    "chat_stream",
    "delete",
    "current_chat_id",
    "get_parent_message_id",
    "set_parent_message_id",
]

_client = ChatClient()


def configure(**kwargs: Any) -> None:
    """Replace the module's default client configuration.

    Common options: cookie, timeout, locale, device_id, shumei_device_id.
    """
    global _client
    new_client = ChatClient(**kwargs)
    old_client = _client
    _client = new_client
    old_client.close()


def current_chat_id() -> str | None:
    """Return the most recently created chat session ID."""
    return _client.current_chat_id


def create() -> str:
    """Create a new chat and return its ID."""
    return _client.create()


def chat(
    prompt: str,
    chat_id: str | None = None,
    *,
    model_type: str = "default",
    thinking_enabled: bool = False,
    search_enabled: bool = False,
) -> str:
    """Send a message and return the full answer. Argument order: chat(prompt, chat_id=None)."""
    return _client.chat(
        prompt,
        chat_id,
        model_type=model_type,
        thinking_enabled=thinking_enabled,
        search_enabled=search_enabled,
    )


def chat_stream(
    prompt: str,
    chat_id: str | None = None,
    *,
    model_type: str = "default",
    thinking_enabled: bool = False,
    search_enabled: bool = False,
    on_delta: DeltaCallback | None = None,
    on_phase: PhaseCallback | None = None,
) -> ChatResult:
    """Send a message with streaming callbacks; returns ChatResult(text, thinking)."""
    return _client.chat_stream(
        prompt,
        chat_id,
        model_type=model_type,
        thinking_enabled=thinking_enabled,
        search_enabled=search_enabled,
        on_delta=on_delta,
        on_phase=on_phase,
    )


def get_parent_message_id(chat_id: str) -> int | None:
    return _client.get_parent_message_id(chat_id)


def set_parent_message_id(chat_id: str, message_id: int | None) -> None:
    _client.set_parent_message_id(chat_id, message_id)


def delete(chat_id: str | Iterable[str] | None = None) -> bool:
    """Delete a chat by ID; omit ID to delete the most recently created chat."""
    return _client.delete(chat_id)
