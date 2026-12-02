"""離線測試：不連網，用假的 SSE 封包驗證思考內容與回答內容是否正確分離。"""

import json

from chat import ChatClient, ChatResult
from chat.client import _StreamParser


def _sse(event, data):
    return [f"event: {event}", f"data: {json.dumps(data, ensure_ascii=False)}", ""]


class _FakeResponse:
    status_code = 200

    def __init__(self, lines):
        self._lines = lines

    def raise_for_status(self):
        return None

    def iter_lines(self, decode_unicode=True):
        yield from self._lines

    def close(self):
        return None


class _FakeHttp:
    def __init__(self, lines):
        self.lines = lines
        self.headers = {}

    def post(self, url, **kwargs):
        return _FakeResponse(self.lines)

    def close(self):
        pass


def _client_with(lines):
    client = ChatClient()
    client._http = _FakeHttp(lines)
    client._get_pow_header = lambda chat_id: "pow"   # 跳過 PoW 計算
    return client


def _stream_lines(message_id=7):
    lines = []
    lines += _sse("ready", {"request_message_id": 6, "response_message_id": message_id})
    # 快照：思考片段 + 回答片段（空）
    lines += _sse("update_session", {"v": {"response": {"fragments": [
        {"id": 1, "type": "THINK", "content": "先想一下"},
    ]}}})
    lines += ["data: " + json.dumps({"p": "response/fragments", "o": "APPEND", "v": [
        {"id": message_id, "type": "RESPONSE", "content": ""},
    ]}, ensure_ascii=False), ""]
    lines += ["data: " + json.dumps({"p": "response/fragments/-1/content", "o": "APPEND", "v": "，所以"}), ""]
    lines += ["data: " + json.dumps({"v": "我想到了"}), ""]
    lines += ["data: " + json.dumps({"p": "response/status", "v": "FINISHED"}), ""]
    lines += ["data: [DONE]", ""]
    return lines


def test_thinking_and_response_are_separated():
    seen = []
    client = _client_with(_stream_lines())
    result = client.chat_stream("hi", "chat-1", thinking_enabled=True,
                                on_delta=lambda kind, piece: seen.append((kind, piece)))
    assert isinstance(result, ChatResult)
    assert result.thinking == "先想一下"
    assert result.text == "，所以我想到了"
    # 回呼的種類必須正確，且 response 不含 thinking 的字
    assert ("thinking", "先想一下") in seen
    assert all(kind in ("thinking", "response") for kind, _ in seen)
    assert "先想一下" not in result.text


def test_parent_message_id_is_recorded_and_restorable():
    client = _client_with(_stream_lines(message_id=42))
    client.chat_stream("hi", "chat-1")
    assert client.get_parent_message_id("chat-1") == 42
    fresh = ChatClient()
    fresh.set_parent_message_id("chat-1", 42)
    assert fresh.get_parent_message_id("chat-1") == 42


def test_index_points_to_thinking_fragment():
    p = _StreamParser()
    p.response_message_id = 9
    p.feed({"v": {"response": {"fragments": [
        {"id": 1, "type": "THINK", "content": ""},
        {"id": 9, "type": "RESPONSE", "content": ""},
    ]}}})
    # 指定 index 0（THINK）的增量應歸為 thinking
    assert p.feed({"p": "response/fragments/0/content", "o": "APPEND", "v": "推理"}) == [("thinking", "推理")]
    assert p.feed({"p": "response/fragments/-1/content", "o": "APPEND", "v": "答案"}) == [("response", "答案")]


def test_unknown_fragment_types_are_ignored():
    p = _StreamParser()
    out = p.feed({"p": "response/fragments", "o": "APPEND", "v": [
        {"id": 3, "type": "SEARCH", "content": "搜尋結果"},
    ]})
    assert out == []
    assert p.feed({"p": "response/fragments/-1/content", "o": "APPEND", "v": "不應出現"}) == []


def test_on_delta_exception_propagates():
    class Stop(Exception):
        pass

    def boom(kind, piece):
        raise Stop()

    client = _client_with(_stream_lines())
    try:
        client.chat_stream("hi", "chat-1", on_delta=boom)
    except Stop:
        return
    raise AssertionError("回呼的例外應該往外拋出")


def test_token_sets_bearer_header_and_auth_code_maps_to_auth_error():
    import pytest
    from chat import AuthenticationError
    c = ChatClient(token='"abc123"')
    assert c._http.headers["Authorization"] == "Bearer abc123"
    with pytest.raises(AuthenticationError):
        ChatClient._check_envelope({"code": 0, "data": {"biz_code": 40003, "biz_msg": "x"}})
    with pytest.raises(AuthenticationError):
        ChatClient._check_envelope({"code": 40003, "msg": "INVALID_TOKEN"})


def test_snapshot_fragment_with_different_id_is_kept():
    p = _StreamParser()
    p.response_message_id = 8
    out = p.feed({"v": {"response": {"message_id": 8, "fragments": [
        {"id": 3, "type": "RESPONSE", "content": "請求"},
    ]}}})
    assert out == [("response", "請求")]
    p2 = _StreamParser()
    p2.response_message_id = 8
    assert p2.feed({"v": {"response": {"message_id": 5, "fragments": [
        {"id": 3, "type": "RESPONSE", "content": "舊內容"},
    ]}}}) == []


def test_fragment_list_without_op_does_not_misclassify_response():
    """回歸測試：思考模式下，DeepSeek 會送出沒有 o 欄位的完整片段清單；回答不可被歸到思考。"""
    p = _StreamParser()
    p.response_message_id = 6
    out = []
    out += p.feed({"v": {"response": {"message_id": 6, "fragments": [{"id": 2, "type": "THINK", "content": ""}]}}})
    out += p.feed({"p": "response/fragments/-1/content", "o": "APPEND", "v": "问"})
    out += p.feed({"p": "response/fragments", "v": [
        {"id": 2, "type": "THINK", "content": "问题想法"},
        {"id": 3, "type": "RESPONSE", "content": "請求"},
    ]})
    out += p.feed({"p": "response/fragments/-1/content", "o": "APPEND", "v": "已被接受"})
    assert "".join(t for k, t in out if k == "response") == "請求已被接受"
    assert "".join(t for k, t in out if k == "thinking") == "问题想法"   # 不重複送出已送過的「问」
