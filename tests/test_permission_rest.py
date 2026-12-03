"""權限系統、拒絕回報、限流休息重試的離線測試。"""
import asyncio
import types

import pytest

import api
import main
from chat import RateLimitError
from chat.client import ChatClient


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    monkeypatch.setattr(main, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(main, "RECENT_FILE", tmp_path / "data" / "recent.json")
    monkeypatch.setattr(main, "LOG_DIR", tmp_path / "data" / "logs")
    monkeypatch.setattr(main, "SETTINGS_FILE", tmp_path / "data" / "settings.json")
    main.RUNTIME.clear()
    main.CACHE.clear()
    main.set_root(root.resolve())
    monkeypatch.setattr(main, "ds_create_session", lambda: "fake-session")
    yield root
    main.RUNTIME.clear()
    main.CACHE.clear()
    main.ACTIVE_ROOT = None


def _ai_script(monkeypatch, replies, seen):
    it = iter(replies)

    def fake_call(chat_id, parent_id, prompt, thinking, stream, search=False):
        seen.append(prompt)
        answer = next(it)
        stream["answer_chars"] += len(answer)
        return types.SimpleNamespace(text=answer, thinking=""), 1

    monkeypatch.setattr(main, "_call_ds", fake_call)


def _new_cid():
    return asyncio.run(main.create_conv())["id"]


async def _drive(cid, text, decisions):
    """執行一回合；每當出現待確認的操作，就依序套用 decisions 的決定（True=同意）。"""
    rt = main.RUNTIME[cid]
    task = asyncio.create_task(main.run_turn(cid, text, False))
    while not task.done():
        fut = rt.get("approval")
        if fut is not None and not fut.done() and decisions:
            fut.set_result(decisions.pop(0))
        await asyncio.sleep(0.01)
    await task


def _prepare(cid, env):
    main.RUNTIME[cid] = {"task": None, "approval": None, "ctx": main.Ctx(root=env), "stream": main.new_stream_state()}


# ── 權限判斷 ─────────────────────────────────────────────────
def test_needs_approval_modes(monkeypatch):
    monkeypatch.setattr(main, "PERMISSION", "ask_all")
    assert main.needs_approval("basic.!!", False) is True
    monkeypatch.setattr(main, "PERMISSION", "ask_danger")
    assert main.needs_approval("basic.!!", False) is False
    assert main.needs_approval("basic.--", False) is True          # 刪除屬於危險動作
    assert main.needs_approval("basic.#=", False) is True          # PowerShell
    assert main.needs_approval("basic.+", True) is True            # AI 以 @ 標記
    monkeypatch.setattr(main, "PERMISSION", "allow_all")
    assert main.needs_approval("basic.--", True) is False


def test_danger_list_covers_delete_and_shell():
    for name in ("basic.--", "basic.---", "basic.#=", "basic./-", "extra.other.mail.send"):
        assert name in api.DANGEROUS_APIS


def test_permission_saved_and_loaded(env, monkeypatch):
    monkeypatch.setattr(main, "PERMISSION", "ask_danger")
    main.save_permission("allow_all")
    assert main.PERMISSION == "allow_all"
    assert main.load_permission() == "allow_all"
    (main.DATA_DIR / "settings.json").write_text("{bad json", encoding="utf-8")
    assert main.load_permission() == main.DEFAULT_PERMISSION


# ── 拒絕後回報給 AI ─────────────────────────────────────────
def test_run_block_denial_lists_skipped(env):
    (env / "a.txt").write_text("x", encoding="utf-8")
    body = 'API.basic.--(path="#\\a.txt");\nAPI.basic.+++(dir="#", name="new");'
    ctx = api.Ctx(root=env)
    ctx.needs_approval = lambda n, m: True

    async def deny(step):
        return False

    async def run():
        return await api.run_block(ctx, body, lambda *a, **k: {}, deny)

    res = asyncio.run(run())
    assert len(res.denied) == 1 and "basic.--" in res.denied[0]
    assert len(res.skipped) == 1 and "basic.+++" in res.skipped[0]
    assert (env / "a.txt").exists()
    assert not (env / "new").exists()


def test_denied_request_reported_to_ai_end_to_end(env, monkeypatch):
    monkeypatch.setattr(main, "PERMISSION", "ask_danger")
    (env / "a.txt").write_text("x", encoding="utf-8")
    first = ('請求已被接受\n```\n// API\n'
             'API.basic.--(path="#\\a.txt");\nAPI.basic.+++(dir="#", name="new");\n```\n任務已完成')
    done = "請求已被接受\n```\n// RESPONSE\n好的\n```\n任務已完成"
    seen = []
    _ai_script(monkeypatch, [first, done], seen)
    cid = _new_cid()
    _prepare(cid, env)
    asyncio.run(_drive(cid, "刪掉 a.txt", [False]))
    assert (env / "a.txt").exists()
    assert not (env / "new").exists()
    feedback = seen[1]
    assert "用戶拒絕了以下 1 項請求" in feedback
    assert "basic.--" in feedback
    assert "因為上述請求被拒絕，以下語句也沒有執行" in feedback
    assert "basic.+++" in feedback
    assert "請不要重新執行被拒絕的請求" in feedback


def test_approved_delete_runs(env, monkeypatch):
    monkeypatch.setattr(main, "PERMISSION", "ask_danger")
    (env / "a.txt").write_text("x", encoding="utf-8")
    first = '請求已被接受\n```\n// API\nAPI.basic.--(path="#\\a.txt");\n```\n任務已完成'
    done = "請求已被接受\n```\n// RESPONSE\n好的\n```\n任務已完成"
    seen = []
    _ai_script(monkeypatch, [first, done], seen)
    cid = _new_cid()
    _prepare(cid, env)
    asyncio.run(_drive(cid, "刪掉 a.txt", [True]))
    assert not (env / "a.txt").exists()


def test_safe_api_skips_prompt_in_ask_danger(env, monkeypatch):
    monkeypatch.setattr(main, "PERMISSION", "ask_danger")
    (env / "a.txt").write_text("x", encoding="utf-8")
    first = ('請求已被接受\n```\n// API\n'
             'DEFINE f = API.basic.!!(dir="#", low=1, high=-1);\nRETURN f;\n```\n等待回傳結果')
    done = "請求已被接受\n```\n// RESPONSE\n完成\n```\n任務已完成"
    seen = []
    _ai_script(monkeypatch, [first, done], seen)
    cid = _new_cid()
    _prepare(cid, env)
    asyncio.run(_drive(cid, "列出檔案", []))          # 不應出現任何待確認操作，decisions 留空也能完成
    assert "回傳結果如下" in seen[1]


# ── 限流：休息 + 自動重試 ───────────────────────────────────
def test_rate_limit_rests_then_retries(env, monkeypatch):
    monkeypatch.setattr(main, "REST_WAITS", (0,))
    calls = {"n": 0}

    def fake_call(chat_id, parent_id, prompt, thinking, stream, search=False):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RateLimitError("消息发送过于频繁")
        stream["answer_chars"] += 2
        return types.SimpleNamespace(text="好", thinking=""), 9

    monkeypatch.setattr(main, "_call_ds", fake_call)
    conv = {"ds_chat_id": "s", "ds_parent_id": None}
    stream = main.new_stream_state()
    text, _ = asyncio.run(main.ask_ai(conv, "hi", False, stream))
    assert text == "好"
    assert calls["n"] == 3
    assert stream["rest_count"] == 2
    assert conv["ds_parent_id"] == 9


def test_rate_limit_gives_up_after_max(env, monkeypatch):
    monkeypatch.setattr(main, "REST_WAITS", (0,))
    monkeypatch.setattr(main, "MAX_REST_RETRIES", 3)

    def always_limited(*a, **k):
        raise RateLimitError("消息发送过于频繁")

    monkeypatch.setattr(main, "_call_ds", always_limited)
    with pytest.raises(RuntimeError, match="持續限流"):
        asyncio.run(main.ask_ai({"ds_chat_id": "s", "ds_parent_id": None}, "hi", False, main.new_stream_state()))


def test_rest_wait_sequence_grows():
    waits = [main.REST_WAITS[min(i, len(main.REST_WAITS) - 1)] for i in range(8)]
    assert waits[0] < waits[2] < waits[-1]
    assert waits[-1] == main.REST_WAITS[-1]


# ── client：hint 事件解析 ────────────────────────────────────
class _FakeResp:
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
    headers = {}

    def __init__(self, lines):
        self.lines = lines

    def post(self, url, **kwargs):
        return _FakeResp(self.lines)

    def close(self):
        pass


def test_hint_rate_limit_raises_rate_limit_error():
    import json
    lines = [
        "event: ready", 'data: {"response_message_id": 2}', "",
        "event: hint",
        'data: ' + json.dumps({"type": "error", "content": "消息发送过于频繁，请稍后重试",
                                "finish_reason": "rate_limit_reached"}, ensure_ascii=False), "",
        "event: close", 'data: {"click_behavior": "retry"}', "",
    ]
    client = ChatClient()
    client._http = _FakeHttp(lines)
    client._get_pow_header = lambda chat_id: "pow"
    with pytest.raises(RateLimitError):
        client.chat_stream("hi", "chat-1")


def test_list_empty_dir_returns_empty(env):
    ctx = api.Ctx(root=env)
    assert api.API_REGISTRY["basic.!!"].fn(ctx, dir="#", low=1, high=-1) == {"#low": 1, "#high": 0, "items": []}


def test_error_forces_reply_even_when_waiting_user(env, monkeypatch):
    monkeypatch.setattr(main, "PERMISSION", "allow_all")
    (env / "exists.txt").write_text("x", encoding="utf-8")
    first = ('請求已被接受\n```\n// API\n'
             'API.basic.++(dir="#", name="exists.txt");\n```\n等待用戶請求')
    done = "請求已被接受\n```\n// RESPONSE\n好\n```\n任務已完成"
    seen = []
    _ai_script(monkeypatch, [first, done], seen)
    cid = _new_cid()
    _prepare(cid, env)
    asyncio.run(_drive(cid, "建立檔案", []))
    assert len(seen) == 2                       # 即使 AI 以「等待用戶請求」結尾，錯誤也要回報
    assert "已存在同名" in seen[1]


def test_user_facing_paths_are_plain():
    title = api.human_title("basic.--", {"path": "#\\a.txt"})
    assert "工作資料夾" in title and "#" not in title


def test_prompt_has_plain_language_rule_once():
    text = main.PROMPT_TEMPLATE
    assert text.count("不要提到「#」") == 1
    assert "{{ROOT_PATH}}" in text


def test_start_url_opens_browser(monkeypatch):
    import webbrowser
    opened = []
    monkeypatch.setattr(api.os, "startfile", None, raising=False)
    monkeypatch.setattr(webbrowser, "open", lambda u: opened.append(u) or True)
    r = api.API_REGISTRY["basic./+"].fn(api.Ctx(root=api.Path(".")), process="https://example.com/a")
    assert r["status"] == "OK" and opened == ["https://example.com/a"]


def test_start_url_rejects_other_schemes(tmp_path):
    with pytest.raises(api.ApiError):
        api.API_REGISTRY["basic./+"].fn(api.Ctx(root=tmp_path), process="ftp://example.com/x")


def test_prompt_mentions_return_rule_once():
    t = main.PROMPT_TEMPLATE
    assert t.count("忘記加RETURN") == 1
    assert "雙引號包起來" in t


def test_unparsable_statement_title_and_raw(env):
    steps = []

    def emit(kind, title, status="ok", detail=""):
        step = {"kind": kind, "text": title, "status": status, "detail": detail, "raw": "", "output": []}
        steps.append(step)
        return step

    async def approve(step):
        return True

    body = "text='import tkinter\ndef x'"
    asyncio.run(api.run_block(api.Ctx(root=env), body, emit, approve))
    bad = [s for s in steps if s["kind"] == "error"]
    assert bad and bad[0]["text"] == "無法解析的語句"        # 標題固定，不再是整段語句
    assert bad[0]["raw"].startswith("text='import tkinter")    # 原始語句放在 raw，展開才看得到


@pytest.mark.skip(reason="依賴已刪除的 STARTUP_PICKER（啟動選擇器）；功能移除後未更新此測試")
def test_first_selection_creates_shortcut_and_relaunches(env, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    created = []

    def fake_create(root):
        (root / main.SHORTCUT_NAME).write_text("lnk", encoding="utf-8")
        created.append(root)

    monkeypatch.setattr(main, "create_shortcut", fake_create)
    monkeypatch.setattr(main, "STARTUP_PICKER", True)
    monkeypatch.setattr(main, "stop_server_later", lambda delay=0.5: None)
    monkeypatch.setattr(main, "PENDING_RELAUNCH", None)
    launched = []
    monkeypatch.setattr(main, "relaunch_now", lambda info: launched.append(info))

    async def go():
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as c:
            return (await c.post("/api/select", json={"path": str(env)})).json()

    r = asyncio.run(go())
    assert r == {"ok": True, "relaunch": True}
    assert created and created[0] == env.resolve()
    assert main.PENDING_RELAUNCH["shortcut"] == env.resolve() / main.SHORTCUT_NAME
    main.relaunch_now(main.PENDING_RELAUNCH)
    assert launched and launched[0]["root"] == env.resolve()


@pytest.mark.skip(reason="依賴已刪除的 STARTUP_PICKER（啟動選擇器）；功能移除後未更新此測試")
def test_switch_after_startup_does_not_relaunch(env, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    monkeypatch.setattr(main, "STARTUP_PICKER", False)
    monkeypatch.setattr(main, "create_shortcut", lambda root: None)

    async def go():
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as c:
            return (await c.post("/api/select", json={"path": str(env)})).json()

    assert asyncio.run(go()) == {"ok": True}
