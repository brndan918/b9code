"""Exceptions exposed by the chat package."""


class ChatError(RuntimeError):
    """Base exception for API and protocol errors."""


class AuthenticationError(ChatError):
    """Raised when the remote service rejects the current session."""


class PowError(ChatError):
    """Raised when the proof-of-work challenge cannot be solved."""


class RateLimitError(ChatError):
    """DeepSeek 回報訊息發送過於頻繁（限流）；呼叫端應休息一段時間後再重試。"""
