import json

import pytest

from chat.client import ChatClient, MODEL_CATALOG


class FakeResponse:
    def __init__(self, *, status=200, payload=None, lines=None):
        self.status_code = status
        self._payload = payload
        self._lines = lines or []
        self.text = json.dumps(payload or {})
        self.closed = False

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def iter_lines(self, decode_unicode=True):
        yield from self._lines

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self):
        self.headers = {"Cookie": "test-cookie"}
        self.request_calls = []
        self.post_calls = []
        self.request_response = None
        self.post_response = None

    def request(self, method, url, **kwargs):
        self.request_calls.append((method, url, kwargs))
        return self.request_response

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return self.post_response

    def close(self):
        pass


def make_client():
    client = ChatClient(cookie="test-cookie")
    fake = FakeSession()
    client._http.close()
    client._http = fake
    return client, fake


def sse_response(response_id="assistant-001", text="hello"):
    lines = [
        'data: ' + json.dumps({"response.created": {"response_id": response_id}}),
        'data: ' + json.dumps({"choices": [{"delta": {"phase": "answer", "content": text}}], "response_id": response_id}),
    ]
    return FakeResponse(lines=lines)


def test_screenshot_models_are_all_registered():
    assert len(MODEL_CATALOG) == 6
    assert {m["id"] for m in MODEL_CATALOG} == {
        "qwen3.7-plus", "qwen4-max", "qwen3.8-max",
        "qwen3.8-omni-flash", "qwen3.7-max", "qwen3.5-omni-plus",
    }


def test_auto_mode_is_rejected():
    with pytest.raises(ValueError, match="不提供自動模式"):
        ChatClient._normalize_mode("auto", None)


def test_create_uses_selected_model():
    client, fake = make_client()
    fake.request_response = FakeResponse(payload={"success": True, "data": {"id": "chat-1"}})
    chat_id = client.create("Qwen3.7-Plus")
    assert chat_id == "chat-1"
    method, url, kwargs = fake.request_calls[-1]
    assert method == "POST"
    assert url.endswith("/api/v2/chats/new")
    assert kwargs["json"]["models"] == ["qwen3.7-plus"]


def test_fast_mode_sets_fast_and_never_auto():
    client, fake = make_client()
    client._active_chat_id = "chat-1"
    client._parent_message_ids["chat-1"] = None
    client._chat_models["chat-1"] = "qwen4-max"
    fake.post_response = sse_response()
    result = client.chat_stream("hello", "chat-1", mode="fast")
    body = fake.post_calls[-1][1]["json"]
    config = body["messages"][0]["feature_config"]
    assert config["thinking_enabled"] is False
    assert config["auto_thinking"] is False
    assert config["thinking_mode"] == "Fast"
    assert result.text == "hello"


def test_thinking_mode_sets_thinking():
    client, fake = make_client()
    client._active_chat_id = "chat-1"
    client._parent_message_ids["chat-1"] = None
    client._chat_models["chat-1"] = "qwen4-max"
    fake.post_response = sse_response()
    client.chat_stream("hello", "chat-1", mode="thinking")
    config = fake.post_calls[-1][1]["json"]["messages"][0]["feature_config"]
    assert config["thinking_enabled"] is True
    assert config["auto_thinking"] is False
    assert config["thinking_mode"] == "Thinking"


def test_omni_plus_rejects_thinking_mode():
    client, fake = make_client()
    client._active_chat_id = "chat-1"
    client._parent_message_ids["chat-1"] = None
    client._chat_models["chat-1"] = "qwen3.5-omni-plus"
    with pytest.raises(ValueError, match="不支援思考模式"):
        client.chat_stream("hello", "chat-1", mode="thinking")
    assert not fake.post_calls


def test_resume_chat_restores_current_response_id():
    client, fake = make_client()
    fake.request_response = FakeResponse(payload={
        "success": True,
        "data": {
            "id": "chat-1",
            "currentId": "assistant-123",
            "currentResponseIds": ["assistant-123"],
            "models": None,
            "chat": {"history": {"messages": {
                "user-123": {"id": "user-123", "role": "user", "models": ["qwen4-max"]},
                "assistant-123": {"id": "assistant-123", "role": "assistant", "model": "qwen4-max"},
            }}},
        },
    })
    data = client.resume_chat("chat-1")
    assert data["id"] == "chat-1"
    assert client.get_parent_message_id("chat-1") == "assistant-123"
    method, url, kwargs = fake.request_calls[-1]
    assert method == "GET"
    assert url.endswith("/api/v2/chats/chat-1")
    assert kwargs["params"] == {"direction": "up", "limit": 10}


def test_continue_chat_loads_parent_then_posts():
    client, fake = make_client()
    fake.request_response = FakeResponse(payload={
        "success": True,
        "data": {
            "id": "chat-1", "currentId": "assistant-prev",
            "currentResponseIds": ["assistant-prev"], "models": ["qwen4-max"],
            "chat": {"history": {"messages": {"assistant-prev": {"role": "assistant", "model": "qwen4-max"}}}},
        },
    })
    fake.post_response = sse_response("assistant-next", "continued")
    result = client.continue_chat("chat-1", "continue", mode="fast")
    body = fake.post_calls[-1][1]["json"]
    assert body["parentId"] == "assistant-prev"
    assert result.text == "continued"
    assert client.get_parent_message_id("chat-1") == "assistant-next"


def test_delete_uses_confirmed_endpoint_and_clears_local_cursor():
    client, fake = make_client()
    client._active_chat_id = "chat-1"
    client._parent_message_ids["chat-1"] = "assistant-1"
    client._chat_models["chat-1"] = "qwen4-max"
    fake.request_response = FakeResponse(payload={"success": True, "data": {"status": True}})
    assert client.delete("chat-1") is True
    method, url, _ = fake.request_calls[-1]
    assert method == "DELETE"
    assert url.endswith("/api/v2/chats/chat-1")
    assert client.current_chat_id is None
    assert client.get_parent_message_id("chat-1") is None
