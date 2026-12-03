import sys, asyncio, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main

LOGIN_CALLS = []

def _fake_login():
    LOGIN_CALLS.append(1)
    main.DEEPSEEK_TOKEN = "t" * 40
    main._client = None

main.run_login_flow = _fake_login
main.DEEPSEEK_TOKEN = "t" * 40
from api import Ctx

ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print("PASS", name)
    else: fail += 1; print("FAIL", name, extra)

def setup(script, approve_answers=()):
    root = Path(tempfile.mkdtemp(prefix="e2e_root_")).resolve()
    main.ACTIVE_ROOT = root
    main.DATA_DIR = Path(tempfile.mkdtemp(prefix="e2e_data_"))
    main.save_conv = lambda c: None
    cid = "abcdef012345"
    conv = {"id": cid, "title": "新對話", "created": "", "updated": "", "history": [], "turns": []}
    main.CACHE[cid] = conv
    main.RUNTIME[cid] = {"task": None, "approval": None, "ctx": Ctx(root=root), "stream": main.new_stream_state()}
    seen = []
    def fake(message):
        seen.append(message)
        i = len(seen) - 1
        return script[i] if i < len(script) else '```jsonc\n{"status":"waiting_user","steps":[{"say":"沒有更多劇本"}]}\n```'
    main._ask_deepseek_once = fake
    return root, cid, conv, seen

async def drive(cid, text, answers):
    """執行一輪對話，並自動回答危險操作的確認（answers 依序為 True/False）。"""
    rt = main.RUNTIME[cid]
    task = asyncio.create_task(main.run_turn(cid, text, False))
    idx = 0
    while not task.done():
        fut = rt.get("approval")
        if fut is not None and not fut.done():
            fut.set_result(answers[idx] if idx < len(answers) else False)
            idx += 1
        await asyncio.sleep(0.01)
    await task
    return idx

orig_sleep = asyncio.sleep

# ---------- 場景一：格式錯誤修正 → 建立 → 結果回傳 → 完成 ----------
script1 = [
    "我來處理", # 1) 格式錯誤（不是 JSON）
    '''```jsonc
{
  "status": "waiting_result",
  "steps": [
    {"say": "我先建立資料夾並寫入檔案。"},
    // 建立資料夾
    {"api": "dir.create", "args": {"dir": "#", "name": "demo"}},
    // 寫入內容
    {"api": "file.create", "args": {"dir": "#/demo", "name": "todo.txt", "text": """第一行 "引號"
第二行"""}},
    {"api": "file.replace", "args": {"path": "#/demo/todo.txt", "old": "不存在", "new": "x"}}
  ]
}
```''',  # 2) 有註解、多行字串、一個會失敗的替換
    '''```jsonc
{"status": "done", "steps": [{"say": "已完成。"}]}
```''',  # 3) 收到錯誤後修正完成
]
root, cid, conv, seen = setup(script1)
asyncio.run(drive(cid, "幫我建立 demo 資料夾並寫入 todo", []))
turn = conv["turns"][-1]
check("格式錯誤會回饋具體原因並重試", len(seen) == 3 and "格式不正確" in seen[1] and "JSON" in seen[1], seen[1][:200] if len(seen) > 1 else "")
check("資料夾與多行檔案已建立", (root / "demo").is_dir() and (root / "demo" / "todo.txt").read_text(encoding="utf-8") == '第一行 "引號"\n第二行')
notes = [s["text"] for s in turn["steps"] if s["kind"] == "note"]
check("註解以 note 顯示", notes == ["建立資料夾", "寫入內容"], str(notes))
api_steps = [s for s in turn["steps"] if s["kind"] == "api"]
check("API 步驟依序顯示", len(api_steps) == 3 and api_steps[2]["status"] == "error", str([s["status"] for s in api_steps]))
check("結果以 JSON 回傳給 AI（含 ERROR）", "【先前的對話紀錄】" in seen[2] and '"status": "ERROR"' in seen[2] and "找不到 old 文字" in seen[2], seen[2][-600:])
check("先前的格式錯誤回饋標示為系統回饋", "[系統回饋]\n你的輸出格式不正確" in seen[2])
check("最終 end 為 done", turn["end"] == "done", turn["end"])
check("每輪都帶完整 prompt", all("你是住在電腦裡的 AI 代理人" in m for m in seen))
check("prompt 中用戶要求已替換", all("幫我建立 demo 資料夾並寫入 todo" in m for m in seen) and all("{user prompt here}" not in m for m in seen))

# ---------- 場景二：危險操作確認（同意與拒絕）----------
script2 = [
    '''```jsonc
{"status":"waiting_result","steps":[
  {"api":"file.delete","args":{"path":"#/demo/todo.txt"}},
  {"api":"dir.create","args":{"dir":"#","name":"after"}}
]}
```''',
    '''```jsonc
{"status":"done","steps":[{"say":"好的，我不刪除。"}]}
```''',
]
root2, cid2, conv2, seen2 = setup(script2)
(root2 / "demo").mkdir(); (root2 / "demo" / "todo.txt").write_text("x", encoding="utf-8")
answered = asyncio.run(drive(cid2, "刪掉 todo", [False]))
turn2 = conv2["turns"][-1]
check("拒絕時會詢問一次", answered == 1)
check("拒絕後檔案保留", (root2 / "demo" / "todo.txt").exists())
check("拒絕後後續步驟不執行", not (root2 / "after").exists())
check("拒絕會回饋給 AI", len(seen2) == 2 and "用戶拒絕了以下操作" in seen2[1], seen2[1][-300:] if len(seen2) > 1 else "")
check("拒絕步驟狀態為 denied", any(s["status"] == "denied" for s in turn2["steps"]))

# 同意的情況
script3 = [script2[0], script2[1]]
root3, cid3, conv3, seen3 = setup(script3)
(root3 / "demo").mkdir(); (root3 / "demo" / "todo.txt").write_text("x", encoding="utf-8")
asyncio.run(drive(cid3, "刪掉 todo", [True]))
check("同意後執行刪除並繼續", not (root3 / "demo" / "todo.txt").exists() and (root3 / "after").is_dir())

# ---------- 場景三：waiting_user 會停下來等用戶 ----------
script4 = ['```jsonc\n{"status":"waiting_user","steps":[{"say":"請問要存到哪個資料夾？"}]}\n```']
root4, cid4, conv4, seen4 = setup(script4)
asyncio.run(drive(cid4, "幫我存檔", []))
check("waiting_user 不會再送請求", len(seen4) == 1 and conv4["turns"][-1]["end"] == "waiting_user")

# ---------- 場景四：waiting_result 但沒有任何 API ----------
script5 = ['```jsonc\n{"status":"waiting_result","steps":[{"say":"等一下"}]}\n```', '```jsonc\n{"status":"done","steps":[]}\n```']
root5, cid5, conv5, seen5 = setup(script5)
asyncio.run(drive(cid5, "測試", []))
check("waiting_result 沒有 API 會提醒", len(seen5) == 2 and "沒有任何 API 操作" in seen5[1])

# ---------- 場景五：多輪 render_history 格式 ----------
hist = [{"role": "user", "content": "任務"}, {"role": "assistant", "content": "A"},
        {"role": "user", "content": "回饋", "kind": main.FEEDBACK}, {"role": "user", "content": "最新"}]
m = main.build_user_message(hist)
check("多輪紀錄標示正確", "[用戶]\n任務" in m and "[AI]\nA" in m and "[系統回饋]\n回饋" in m and m.count("【目前的最新內容】") == 1)

# ---------- 場景六：token 失效 → 自動重新登入一次；仍失敗就停止（不無限重試） ----------
from chat import AuthenticationError
from chat.client import ChatClient
calls6 = {"n": 0}
def invalid(message):
    calls6["n"] += 1
    raise AuthenticationError("DeepSeek 登入 token 無效或已過期（INVALID_TOKEN）")
main._ask_deepseek_once = invalid
main.RATE_LIMIT_UNTIL = 0.0
LOGIN_CALLS.clear()
try:
    asyncio.run(main.ask_ai([{"role": "user", "content": "hi"}]))
    check("token 失效會拋出錯誤", False)
except RuntimeError as e:
    check("token 失效：自動登入一次後仍失敗就停止", calls6["n"] == 2 and len(LOGIN_CALLS) == 1 and "重新登入後仍失敗" in str(e), str(calls6) + str(LOGIN_CALLS))
try:
    ChatClient._check_envelope({"code": 40003, "msg": "INVALID_TOKEN"})
    check("chat 模組：40003 轉為 AuthenticationError", False)
except AuthenticationError:
    check("chat 模組：40003 轉為 AuthenticationError", True)

# ---------- 場景六之二：沒有 token 時先登入 ----------
main.DEEPSEEK_TOKEN = ""
main._client = None
LOGIN_CALLS.clear()
main._ask_deepseek_once = lambda message: "請求已被接受\n```jsonc\n{\"status\":\"done\",\"steps\":[]}\n```"
statuses = []
out = asyncio.run(main.ask_ai([{"role": "user", "content": "hi"}], on_status=statuses.append))
check("沒有 token 會先自動登入", len(LOGIN_CALLS) == 1 and "done" in out and statuses and "尚未登入" in statuses[0], str(statuses))
main.DEEPSEEK_TOKEN = "t" * 40

# ---------- 場景六之三：.env 的 token 含中文 → 視為無效，自動重新登入（不送出錯誤標頭） ----------
main.DEEPSEEK_TOKEN = "令牌" + "abcdefghijklmnopqrstuvwxyz0123456789"
main._client = None
LOGIN_CALLS.clear()
main._ask_deepseek_once = lambda message: "請求已被接受\n```jsonc\n{\"status\":\"done\",\"steps\":[]}\n```"
out_bad = asyncio.run(main.ask_ai([{"role": "user", "content": "hi"}]))
check("非英文 token 會觸發重新登入", len(LOGIN_CALLS) == 1 and "done" in out_bad)
try:
    from chat.client import ChatClient as _CC
    _CC(token="令牌abc")
    check("chat 模組對非英文 token 給清楚錯誤", False)
except AuthenticationError as e:
    check("chat 模組對非英文 token 給清楚錯誤", "非英文字元" in str(e))
main.DEEPSEEK_TOKEN = "t" * 40

# 關閉 AUTO_LOGIN 時會直接提示，不開瀏覽器
main.AUTO_LOGIN = False
main.DEEPSEEK_TOKEN = ""
try:
    asyncio.run(main.ask_ai([{"role": "user", "content": "hi"}]))
    check("AUTO_LOGIN 關閉時直接提示", False)
except RuntimeError as e:
    check("AUTO_LOGIN 關閉時直接提示", "DEEPSEEK_TOKEN" in str(e) and len(LOGIN_CALLS) == 1)
main.AUTO_LOGIN = True
main.DEEPSEEK_TOKEN = "t" * 40

# ---------- 場景七：token 格式清理 ----------
check("clean_token 純文字", main.clean_token("  abc123  ") == "abc123")
check("clean_token Bearer 前綴", main.clean_token("Bearer abc123") == "abc123")
check("clean_token JSON（userToken 的 value）", main.clean_token('{"value":"abc123","__version":"0"}') == "abc123")
check("clean_token 有引號", main.clean_token('"abc123"') == "abc123")

print(f"\n主流程測試：{ok} 通過，{fail} 失敗")
sys.exit(1 if fail else 0)
