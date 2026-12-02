"""離線測試：網頁搜尋開關的傳遞、搜尋網頁數的計算（去重）。不連網。"""

import asyncio
import json
import types

import main
from chat import ChatClient
from chat.client import _StreamParser


def _data(obj):
    return "data: " + json.dumps(obj, ensure_ascii=False)


class _Resp:
    status_code = 200

    def __init__(self, lines):
        self._lines = lines

    def raise_for_status(self):
        return None

    def iter_lines(self, decode_unicode=True):
        yield from self._lines

    def close(self):
        pass


class _Http:
    def __init__(self, lines):
        self.lines = lines
        self.headers = {}
        self.sent = []

    def post(self, url, **kwargs):
        if "json" in kwargs and "chat_session_id" in (kwargs.get("json") or {}):
            self.sent.append(kwargs["json"])
        return _Resp(self.lines)

    def close(self):
        pass


def _client(lines):
    c = ChatClient()
    c._http = _Http(lines)
    c._get_pow_header = lambda chat_id: "pow"
    return c


SEARCH_FRAG = {"id": 2, "type": "SEARCH", "results": [
    {"url": "https://a.example/1", "title": "甲"},
    {"url": "https://b.example/2", "title": "乙"},
]}


def test_parser_counts_unique_pages_across_snapshot_and_append():
    p = _StreamParser()
    # 快照會帶著搜尋 fragment
    p.feed({"v": {"response": {"fragments": [SEARCH_FRAG]}}})
    assert p.search_count == 2
    # 之後的增量片段又出現同一批網址，不應重複計算
    p.feed({"p": "response/fragments", "o": "APPEND", "v": [SEARCH_FRAG]})
    assert p.search_count == 2
    # 新的網頁才會增加
    p.feed({"p": "response/fragments", "o": "APPEND", "v": [
        {"id": 3, "type": "SEARCH", "results": [{"url": "https://c.example/3"}]}]})
    assert p.search_count == 3


def test_search_fragments_do_not_leak_into_answer_text():
    p = _StreamParser()
    out = p.feed({"p": "response/fragments", "o": "APPEND", "v": [SEARCH_FRAG,
                  {"id": 4, "type": "RESPONSE", "content": ""}]})
    assert out == []                       # 搜尋 fragment 不會變成回答文字
    assert p.search_count == 2


def test_standalone_search_event_is_counted():
    lines = ["event: ready", _data({"response_message_id": 9}), "",
             "event: search_result", _data({"results": [
                 {"url": "https://x.example/1"}, {"url": "https://x.example/2"}]}), "",
             "event: update_session", _data({"v": {"response": {"fragments": [
                 {"id": 1, "type": "RESPONSE", "content": "好"}]}}}), "",
             "data: [DONE]", ""]
    result = _client(lines).chat_stream("hi", "chat-1", search_enabled=True)
    assert result.text == "好"
    assert result.search_count == 2


def test_search_flag_is_sent_in_payload():
    lines = ["event: ready", _data({"response_message_id": 3}), "",
             "event: update_session", _data({"v": {"response": {"fragments": [
                 {"id": 1, "type": "RESPONSE", "content": "ok"}]}}}), "", "data: [DONE]", ""]
    c = _client(lines)
    c.chat_stream("hi", "chat-1", search_enabled=True)
    assert c._http.sent[-1]["search_enabled"] is True
    c.chat_stream("hi", "chat-1", search_enabled=False)
    assert c._http.sent[-1]["search_enabled"] is False


DONE = "請求已被接受\n```\n// RESPONSE\n完成\n```\n任務已完成"


def _run_turn(monkeypatch, tmp_path, search, pages):
    """以假的 DeepSeek 呼叫跑一個回合，回傳 (對話, 傳入的 search 旗標)。"""
    monkeypatch.setattr(main, "ACTIVE_ROOT", tmp_path.resolve())
    monkeypatch.setattr(main, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(main, "PERMISSION", "allow_all")
    main.RUNTIME.clear()
    main.CACHE.clear()
    monkeypatch.setattr(main, "ds_create_session", lambda: "fake-session")
    seen = []

    def fake_call(chat_id, parent_id, prompt, thinking, stream, search=False):
        seen.append(search)
        stream.update(phase="answer", answer_chars=0)
        return types.SimpleNamespace(text=DONE, thinking="", search_count=pages), 1

    monkeypatch.setattr(main, "_call_ds", fake_call)
    cid = asyncio.run(main.create_conv())["id"]
    rt = main.RUNTIME.setdefault(cid, {"task": None, "approval": None, "ctx": None, "stream": None})
    rt["ctx"] = main.Ctx(root=tmp_path)
    rt["stream"] = main.new_stream_state()
    asyncio.run(main.run_turn(cid, "查一下新聞", False, search))
    return main.get_conv(cid), seen


def test_turn_records_search_count_when_enabled(tmp_path, monkeypatch):
    conv, seen = _run_turn(monkeypatch, tmp_path, search=True, pages=5)
    turn = conv["turns"][-1]
    assert seen == [True]
    assert turn["search"] is True and turn["searched"] == 5


def test_turn_without_search_has_no_search_flag(tmp_path, monkeypatch):
    conv, seen = _run_turn(monkeypatch, tmp_path, search=False, pages=0)
    turn = conv["turns"][-1]
    assert seen == [False]
    assert turn["search"] is False and turn["searched"] == 0


def test_send_body_defaults_keep_old_clients_working():
    body = main.SendBody(text="hi")
    assert body.thinking is False and body.search is False
