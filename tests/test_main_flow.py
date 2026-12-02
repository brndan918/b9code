"""離線流程測試：以假的 DeepSeek 回應驗證對話迴圈（不連網、不算 PoW）。"""
import asyncio
import types

import pytest

import main


AI_CREATE = (
    "請求已被接受\n```\n// RESPONSE\n建立 test 資料夾\n```\n"
    "```\n// API\nAPI.basic.+++(dir=\"#\", name=\"test\");\n```\n任務已完成"
)
AI_WAIT_RETURN = (
    "請求已被接受\n```\n// API\n"
    "DEFINE x = API.basic.!!!(dir=\"#\", low=1, high=-1);\n"
    "RETURN x;\n```\n等待回傳結果"
)
AI_BAD_FORMAT = "我來幫你做"
AI_DONE = "請求已被接受\n```\n// RESPONSE\n完成\n```\n任務已完成"


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    monkeypatch.setattr(main, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(main, "RECENT_FILE", tmp_path / "data" / "recent.json")
    monkeypatch.setattr(main, "LOG_DIR", tmp_path / "data" / "logs")
    monkeypatch.setattr(main, "PERMISSION", "allow_all")   # 既有流程測試不需要權限確認
    main.RUNTIME.clear()
    main.CACHE.clear()
    main.set_root(root.resolve())
    yield root
    main.RUNTIME.clear()
    main.CACHE.clear()
    main.ACTIVE_ROOT = None


def _new_conv(monkeypatch, replies, seen):
    """replies: 依序回傳的 (answer, thinking)；seen 會記錄每次送出的 prompt 與 thinking 旗標。"""
    monkeypatch.setattr(main, "ds_create_session", lambda: "fake-session")
    it = iter(replies)

    def fake_call(chat_id, parent_id, prompt, thinking, stream, search=False):
        seen.append((prompt, thinking))
        stream.update(phase="answer", answer_chars=0)
        answer, thinking_text = next(it)
        stream["answer_chars"] += len(answer)  # 模擬串流字元計數
        return types.SimpleNamespace(text=answer, thinking=thinking_text), 100 + len(seen)

    monkeypatch.setattr(main, "_call_ds", fake_call)
    cid = asyncio.run(main.create_conv())["id"]
    return cid


def _run(cid, text, thinking=False):
    rt = main.RUNTIME.setdefault(cid, {"task": None, "approval": None, "ctx": None, "stream": None})
    if rt["ctx"] is None:
        rt["ctx"] = main.Ctx(root=main.ACTIVE_ROOT)
    rt["stream"] = main.new_stream_state()
    asyncio.run(main.run_turn(cid, text, thinking))
    return main.get_conv(cid)


def test_prompt_contains_real_root_and_no_system_role(env, monkeypatch):
    seen = []
    cid = _new_conv(monkeypatch, [(AI_DONE, "")], seen)
    conv = _run(cid, "建立 test 資料夾")
    first_prompt, _ = seen[0]
    assert str(env.resolve()) in first_prompt           # 根目錄實際路徑已填入
    assert "{{ROOT_PATH}}" not in first_prompt
    assert "這次用戶的要求" in first_prompt and "建立 test 資料夾" in first_prompt
    assert conv["ds_chat_id"] == "fake-session"


def test_second_turn_sends_only_feedback_not_rules(env, monkeypatch):
    seen = []
    # 第一則操作失敗（刪除不存在的檔案），AI 仍以「任務已完成」結尾 → 系統應把錯誤回饋給 AI
    failing = "請求已被接受\n```\n// API\nAPI.basic.--(path=\"#\\nope.txt\");\n```\n任務已完成"
    cid = _new_conv(monkeypatch, [(failing, ""), (AI_DONE, "")], seen)
    _run(cid, "刪除 nope.txt")
    assert len(seen) == 2
    assert "執行時發生以下錯誤" in seen[1][0]            # 回合送出的是錯誤回饋
    assert "這次用戶的要求" not in seen[1][0]            # 不會重送規則
    assert "{{ROOT_PATH}}" not in seen[1][0]


def test_return_value_feedback_flow(env, monkeypatch):
    (env / "a").mkdir()
    seen = []
    cid = _new_conv(monkeypatch, [(AI_WAIT_RETURN, ""), (AI_DONE, "")], seen)
    _run(cid, "列出資料夾")
    feedback = seen[1][0]
    assert "回傳結果如下" in feedback and "\"name\": \"a\"" in feedback


def test_thinking_is_shown_separately_and_not_parsed(env, monkeypatch):
    seen = []
    cid = _new_conv(monkeypatch, [(AI_DONE, "我在思考：這裡不能當成回答")], seen)
    conv = _run(cid, "做任何事", thinking=True)
    kinds = [s["kind"] for s in conv["turns"][-1]["steps"]]
    assert "think" in kinds
    think = next(s for s in conv["turns"][-1]["steps"] if s["kind"] == "think")
    assert "不能當成回答" in think["thinking"]
    assert seen[0][1] is True                              # 思考旗標有傳到 DeepSeek 呼叫
    # 思考文字不會出現在回覆步驟中
    responses = [s["text"] for s in conv["turns"][-1]["steps"] if s["kind"] == "response"]
    assert responses == ["完成"]


def test_format_error_is_retried(env, monkeypatch):
    seen = []
    cid = _new_conv(monkeypatch, [(AI_BAD_FORMAT, ""), (AI_DONE, "")], seen)
    _run(cid, "隨便")
    assert "你的輸出格式不正確" in seen[1][0]


def test_stop_flag_aborts_streaming(env, monkeypatch):
    monkeypatch.setattr(main, "ds_create_session", lambda: "fake-session")

    def streaming_call(chat_id, parent_id, prompt, thinking, stream, search=False):
        for _ in range(100):
            if stream["cancel"]:
                raise main.StopRun()
            stream["answer_chars"] += 1
        return types.SimpleNamespace(text="x", thinking=""), 1

    monkeypatch.setattr(main, "_call_ds", streaming_call)
    cid = asyncio.run(main.create_conv())["id"]
    rt = main.RUNTIME.setdefault(cid, {"task": None, "approval": None, "ctx": None, "stream": None})
    rt["ctx"] = main.Ctx(root=main.ACTIVE_ROOT)
    rt["stream"] = main.new_stream_state()
    rt["stream"]["cancel"] = True
    asyncio.run(main.run_turn(cid, "停我", False))
    conv = main.get_conv(cid)
    infos = [s["text"] for s in conv["turns"][-1]["steps"] if s["kind"] == "info"]
    assert "已停止回覆" in infos
