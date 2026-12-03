"""AI Agent 主程式：網頁介面（port 30001）+ DeepSeek 網頁版（串流）+ 對話與執行迴圈。

用法：
  python main.py                      開啟網頁，選擇工作根目錄
  python main.py "D:\\my_project"     直接以該工作根目錄進入對話
  python main.py "D:\\my_project" --debug   Debug 模式：顯示所有日誌（終端機、data\\logs\\、網頁面板）
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import socket
import sys
import threading
import time
import uuid
import webbrowser
from collections import deque
from datetime import datetime
from pathlib import Path

import httpx
import uvicorn
from dotenv import load_dotenv, set_key
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from plumbum import local
from pydantic import BaseModel

# 匯入 api 即會註冊所有 @api 裝飾的 API
from api import (
    PIPE,
    capture_process,
    DANGEROUS_APIS,
    Ctx,
    dump,
    find_unreturned_reads,
    folder_meta,
    normalize_ai_output,
    parse_ai_output,
    run_block,
    split_statements,
)
from chat import AuthenticationError, ChatClient, ChatError, RateLimitError

# .env 永遠以 main.py 所在目錄為準，不受工作根目錄或目前工作目錄影響。
BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
load_dotenv(ENV_FILE, override=True)
SIGN_IN_URL = "https://chat.deepseek.com/sign_in"
ARGS = [a for a in sys.argv[1:] if a != "--debug"]
DEBUG_MODE = "--debug" in sys.argv[1:] or os.environ.get("AGENT_DEBUG", "").lower() in ("1", "true", "yes")

# DeepSeek 網頁版（非官方 API）。多數情況不需要 Cookie；若出現 401/403 再到 .env 設定。
DEEPSEEK_COOKIE = os.environ.get("DEEPSEEK_COOKIE", "").strip()
DEEPSEEK_TOKEN = os.environ.get("DEEPSEEK_TOKEN", "").strip().strip('"')  # 網頁版 userToken（推薦）
AUTH_REQUIRED = not bool(DEEPSEEK_COOKIE or DEEPSEEK_TOKEN)
DS_TIMEOUT = 300                  # 單次請求逾時（秒）
DS_MODEL_TYPE = "default"         # 網頁版模型類型
MAX_ATTEMPTS = 3                  # 連線 / 伺服器錯誤的最大嘗試次數
RETRY_BASE_WAIT = 5               # 第 n 次失敗後等待 n × RETRY_BASE_WAIT 秒
MAX_FORMAT_RETRIES = 2
REST_WAITS = (30, 60, 120, 180, 300)   # 限流時逐次休息的秒數（之後一律 300 秒）
MAX_REST_RETRIES = 12                  # 限流時最多自動重試次數
PERMISSION_MODES = ("ask_all", "ask_danger", "allow_all")
MAX_ROUNDS = 25                   # 單次任務內部回合上限（不顯示給用戶）
PORT = 30001
TITLE_LEN = 15
RECENT_LIMIT = 10
DATA_DIR = BASE_DIR / "data"
RECENT_FILE = DATA_DIR / "recent.json"
PROMPT_FILE = BASE_DIR / "prompt.txt"
ROOT_PLACEHOLDER = "{{ROOT_PATH}}"  # prompt.txt 中會被 Python 替換成實際的工作根目錄
ROOT_FILE_PLACEHOLDER = "{{ROOT_FILE_COUNT}}"
ROOT_FOLDER_PLACEHOLDER = "{{ROOT_FOLDER_COUNT}}"
PROMPT_TEMPLATE = PROMPT_FILE.read_text(encoding="utf-8").replace("\r\n", "\n").strip()

FORMAT_FIX_MSG = (
    "你的輸出格式不正確。請完全依照格式重新輸出：開頭為「請求已被接受」，"
    "程式碼區塊以 // RESPONSE 或 // API 開頭，結尾為「任務已完成」「等待回傳結果」或「等待用戶請求」。"
)
MAX_UNRETURNED_WARNS = 2                # 單次任務內，讀取結果未接住時最多提醒幾次
UNRETURNED_HEADER = (
    "警告：以下讀取類 API 沒有用 DEFINE 接住回傳值，所以它們的結果沒有回傳給你，你無法使用這些資料:\n"
)
UNRETURNED_TAIL = (
    "你確定你沒有要return嗎？如果你需要這些結果，請用 DEFINE 接住並 RETURN"
    "（讀取類 API 可以安全地重新執行，不會造成副作用）。如果確定不需要，請照常回覆，不必理會此警告。"
)
NO_RETURN_MSG = (
    "你以「等待回傳結果」結尾，但沒有任何 RETURN 結果。請用 DEFINE 接住需要的 API 回傳值，"
    "再以 RETURN 回傳；若任務已完成請以「任務已完成」結尾。"
)

log = logging.getLogger("agent")
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_DIR = DATA_DIR / "logs"


class RingHandler(logging.Handler):
    """保留最近的日誌，供網頁除錯面板顯示。"""

    def __init__(self, cap: int = 3000):
        super().__init__()
        self.buf: deque[str] = deque(maxlen=cap)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.buf.append(self.format(record))
        except Exception:  # noqa: BLE001
            pass


RING = RingHandler()


class RedactFilter(logging.Filter):
    """日誌中不得出現 Cookie、Token 等密鑰。"""

    def filter(self, record: logging.LogRecord) -> bool:
        secrets = [v for v in (DEEPSEEK_COOKIE, DEEPSEEK_TOKEN, os.environ.get("TOKEN", "")) if v]
        msg = record.getMessage()
        if any(v in msg for v in secrets):
            for v in secrets:
                msg = msg.replace(v, "***")
            record.msg, record.args = msg, ()
        return True


def setup_logging(debug: bool) -> None:
    fmt = logging.Formatter(LOG_FORMAT)
    level = logging.DEBUG if debug else logging.INFO
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    RING.setFormatter(fmt)
    handlers = [console, RING]
    if debug:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = LOG_DIR / f"agent-{datetime.now():%Y%m%d-%H%M%S}.log"
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(fmt)
        handlers.append(file_handler)
    for h in handlers:
        h.setLevel(level)
        h.addFilter(RedactFilter())
        root.addHandler(h)
    if debug:
        log.info("Debug 模式已開啟，日誌檔：%s", LOG_DIR)


# ══════════════════════ 執行期狀態 ══════════════════════
ACTIVE_ROOT: Path | None = None
SERVER: uvicorn.Server | None = None
CACHE: dict[str, dict] = {}                   # conv id → 對話資料（目前工作目錄）
RUNTIME: dict[str, dict] = {}                 # conv id → {"task", "approval", "ctx", "stream"}


def build_denial(denied: list[str], skipped: list[str]) -> str:
    """用戶拒絕請求時，告訴 AI 哪些請求被拒絕、哪些語句因此未執行。"""
    lines = [f"用戶拒絕了以下 {len(denied)} 項請求，這些操作沒有執行："]
    lines += [f"- {d}" for d in denied]
    if skipped:
        lines += ["", "因為上述請求被拒絕，以下語句也沒有執行："]
        lines += [f"- {s}" for s in skipped]
    lines += ["", "請不要重新執行被拒絕的請求。請告知用戶目前的狀況與接下來的做法，或詢問用戶要如何處理。"]
    return "\n".join(lines)


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ══════════════════════ 權限 ══════════════════════
# ask_all：所有 API 都要用戶確認；ask_danger：只有危險 API（與 AI 以 @ 標記者）要確認；allow_all：全部允許
SETTINGS_FILE = DATA_DIR / "settings.json"
DEFAULT_PERMISSION = "ask_danger"


def load_permission() -> str:
    try:
        mode = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")).get("permission")
    except (OSError, ValueError, AttributeError):
        mode = None
    return mode if mode in PERMISSION_MODES else DEFAULT_PERMISSION


def save_permission(mode: str) -> None:
    global PERMISSION
    PERMISSION = mode
    DATA_DIR.mkdir(exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps({"permission": mode}, ensure_ascii=False), encoding="utf-8")


def needs_approval(name: str, marked: bool) -> bool:
    """依權限設定判斷這個 API 是否需要用戶確認。marked 為 AI 以 @ 標記的危險 API。"""
    if PERMISSION == "allow_all":
        return False
    if PERMISSION == "ask_all":
        return True
    return marked or name in DANGEROUS_APIS


PERMISSION = load_permission()


# ══════════════════════ 儲存 ══════════════════════
def conv_dir() -> Path:
    key = hashlib.sha1(str(ACTIVE_ROOT).lower().encode("utf-8")).hexdigest()[:16]
    d = DATA_DIR / key / "conversations"
    d.mkdir(parents=True, exist_ok=True)
    meta = DATA_DIR / key / "workdir.json"
    if not meta.exists():
        meta.write_text(json.dumps({"path": str(ACTIVE_ROOT)}, ensure_ascii=False), encoding="utf-8")
    return d


def save_conv(conv: dict) -> None:
    try:
        path = conv_dir() / f"{conv['id']}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(conv, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except:
        pass


def check_id(cid: str) -> None:
    if len(cid) != 12 or any(c not in "0123456789abcdef" for c in cid):
        raise HTTPException(400, "對話編號不正確")


def get_conv(cid: str) -> dict:
    check_id(cid)
    if cid in CACHE:
        return CACHE[cid]
    path = conv_dir() / f"{cid}.json"
    if not path.exists():
        raise HTTPException(404, "找不到這個對話")
    conv = json.loads(path.read_text(encoding="utf-8"))
    CACHE[cid] = conv
    return conv


def require_root() -> None:
    if ACTIVE_ROOT is None:
        raise HTTPException(400, "尚未選擇工作根目錄")


def load_recent() -> list[str]:
    try:
        return json.loads(RECENT_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def remember_recent(p: Path) -> None:
    items = [x for x in load_recent() if x.lower() != str(p).lower()]
    items.insert(0, str(p))
    DATA_DIR.mkdir(exist_ok=True)
    RECENT_FILE.write_text(json.dumps(items[:RECENT_LIMIT], ensure_ascii=False, indent=1), encoding="utf-8")


def cancel_task(rt: dict) -> None:
    task = rt.get("task")
    if task is not None and not task.done():
        task.cancel()


SHORTCUT_NAME = "AI.lnk"


def create_shortcut(root: Path) -> None:
    """使用 Python 的 Windows COM API 在工作根目錄建立 AI.lnk；已存在則略過。"""
    if os.name != "nt":
        return

    shortcut_path = root / SHORTCUT_NAME
    if shortcut_path.exists():
        return

    import ctypes

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    def make_guid(value: str) -> GUID:
        import uuid as _uuid
        return GUID.from_buffer_copy(_uuid.UUID(value).bytes_le)

    def com_method(interface, index: int, restype, *argtypes):
        vtable = ctypes.cast(
            interface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
        ).contents
        prototype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        return prototype(vtable[index])

    def check_hresult(hr: int, action: str) -> None:
        if hr < 0:
            raise OSError(f"{action}失敗（HRESULT=0x{hr & 0xFFFFFFFF:08X}）")

    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    ole32.CoInitialize.argtypes = [ctypes.c_void_p]
    ole32.CoInitialize.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None

    # CoInitialize 回傳 S_OK / S_FALSE 都需要配對 CoUninitialize。
    # RPC_E_CHANGED_MODE 表示目前執行緒已用另一種模式初始化，仍可使用 COM。
    hr_init = ole32.CoInitialize(None)
    rpc_e_changed_mode = -2147417850  # 0x80010106
    if hr_init < 0 and hr_init != rpc_e_changed_mode:
        check_hresult(hr_init, "初始化 COM")
    should_uninitialize = hr_init >= 0

    shell_link = ctypes.c_void_p()
    persist_file = ctypes.c_void_p()
    try:
        clsid_shell_link = make_guid("00021401-0000-0000-C000-000000000046")
        iid_shell_link_w = make_guid("000214F9-0000-0000-C000-000000000046")
        iid_persist_file = make_guid("0000010B-0000-0000-C000-000000000046")

        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid_shell_link), None, 1,
            ctypes.byref(iid_shell_link_w), ctypes.byref(shell_link),
        )
        check_hresult(hr, "建立 Windows 捷徑物件")

        target = (
            BASE_DIR / "venv" / "Scripts" / "python.exe"
            if (BASE_DIR / "venv" / "Scripts" / "python.exe").is_file()
            else Path(sys.executable)
        )
        arguments = f'"{BASE_DIR / "main.py"}" "{root}"'

        setters = (
            (20, str(target), "設定捷徑執行程式"),
            (11, arguments, "設定捷徑參數"),
            (9, str(BASE_DIR), "設定捷徑工作目錄"),
            (7, "AI Agent", "設定捷徑描述"),
        )
        for index, value, action in setters:
            hr = com_method(shell_link, index, ctypes.c_long, ctypes.c_wchar_p)(
                shell_link, value
            )
            check_hresult(hr, action)

        query_interface = com_method(
            shell_link, 0, ctypes.c_long,
            ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
        )
        hr = query_interface(
            shell_link, ctypes.byref(iid_persist_file), ctypes.byref(persist_file)
        )
        check_hresult(hr, "取得捷徑儲存介面")

        # IPersistFile::Save 位於 vtable index 6。
        hr = com_method(
            persist_file, 6, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_int
        )(persist_file, str(shortcut_path), 1)
        check_hresult(hr, "儲存 AI.lnk")
    finally:
        if persist_file:
            com_method(persist_file, 2, ctypes.c_ulong)(persist_file)
        if shell_link:
            com_method(shell_link, 2, ctypes.c_ulong)(shell_link)
        if should_uninitialize:
            ole32.CoUninitialize()


def set_root(p: Path | None) -> None:
    global ACTIVE_ROOT
    for rt in RUNTIME.values():
        cancel_task(rt)
        if rt.get("ctx") is not None:
            rt["ctx"].close()
    RUNTIME.clear()
    CACHE.clear()
    ACTIVE_ROOT = p
    if p is not None:
        remember_recent(p)
        try:
            create_shortcut(p)
        except Exception as e:  # noqa: BLE001 — 建立捷徑失敗不影響使用
            log.warning("建立 %s 失敗：%s", SHORTCUT_NAME, e)


# ══════════════════════ DeepSeek（網頁版，透過 chat 模組）══════════════════════
DS_LOCK = threading.Lock()                    # 共用同一個 client，DeepSeek 請求依序進行
_ds: ChatClient | None = None
ds_log = logging.getLogger("agent.deepseek")


class StopRun(Exception):
    """用戶按下停止：在串流回呼中丟出，讓背景執行緒盡快結束。"""


def get_ds() -> ChatClient:
    global _ds
    if _ds is None:
        _ds = ChatClient(cookie=DEEPSEEK_COOKIE or None, token=DEEPSEEK_TOKEN or None, timeout=DS_TIMEOUT)
    return _ds


AUTH_HINT = ("DeepSeek 尚未登入或登入憑證已失效。請開啟 DeepSeek 登入頁，"
             "登入後將 userToken 貼到網頁上的 Token 欄位並儲存。")


def save_deepseek_token(token: str) -> None:
    """將網頁版 userToken 寫入 main.py 所在目錄的 .env，並重設 client。"""
    global DEEPSEEK_TOKEN, _ds, AUTH_REQUIRED
    with DS_LOCK:
        set_key(str(ENV_FILE), "DEEPSEEK_TOKEN", token)
        DEEPSEEK_TOKEN = token
        os.environ["DEEPSEEK_TOKEN"] = token
        _ds = None
        AUTH_REQUIRED = False


def require_deepseek_auth() -> None:
    """憑證失效時顯示 Token 面板，並自動開啟 DeepSeek 登入頁。"""
    global AUTH_REQUIRED
    if AUTH_REQUIRED:
        return
    AUTH_REQUIRED = True
    threading.Timer(0.2, lambda: webbrowser.open(SIGN_IN_URL, new=2)).start()


def new_stream_state() -> dict:
    return {"phase": "idle", "thinking_chars": 0, "answer_chars": 0, "wait_until": 0.0,
            "rest_count": 0, "cancel": False, "search": False, "search_count": 0}


def ds_create_session() -> str:
    with DS_LOCK:
        return get_ds().create()


def ds_delete_session(chat_id: str) -> None:
    """刪除遠端對話（背景執行，失敗只記錄，不影響本機刪除）。"""
    def job() -> None:
        try:
            with DS_LOCK:
                get_ds().delete(chat_id)
        except Exception as e:  # noqa: BLE001
            log.warning("刪除 DeepSeek 對話失敗（不影響本機刪除）：%s", e)
    threading.Thread(target=job, daemon=True).start()


def _call_ds(chat_id: str, parent_id: int | None, prompt: str, thinking: bool, stream: dict,
             search: bool = False):
    """在背景執行緒執行：PoW 計算 + 串流接收。會即時更新 stream 供網頁顯示字元數。"""
    def check() -> None:
        if stream["cancel"]:
            raise StopRun()

    def on_phase(name: str) -> None:
        check()
        stream["phase"] = "pow" if name == "pow" else "stream"

    def on_delta(kind: str, piece: str) -> None:
        check()
        if kind == "thinking":
            stream["phase"] = "thinking"
            stream["thinking_chars"] += len(piece)
        else:
            stream["phase"] = "answer"
            stream["answer_chars"] += len(piece)

    with DS_LOCK:
        ds = get_ds()
        ds.set_parent_message_id(chat_id, parent_id)
        ds_log.debug("送出 DeepSeek 請求 chat=%s thinking=%s search=%s 字元=%d",
                     chat_id, thinking, search, len(prompt))
        result = ds.chat_stream(
            prompt, chat_id, model_type=DS_MODEL_TYPE, thinking_enabled=thinking,
            search_enabled=search, on_delta=on_delta, on_phase=on_phase,
        )
        return result, ds.get_parent_message_id(chat_id)


async def ask_ai(conv: dict, prompt: str, thinking: bool, stream: dict, search: bool = False) -> tuple[str, str]:
    """送出一則訊息並等待完整回覆。回傳 (回答, 思考過程)；思考過程不會進入格式解析。

    - 限流（RateLimitError）：AI 休息一段時間（時間逐次增加）後自動重試，網頁顯示倒數。
    - 其他連線 / 伺服器錯誤：短暫等待後重試，超過 MAX_ATTEMPTS 次才放棄。
    """
    attempt = rests = 0
    while True:
        stream.update(phase="pow", thinking_chars=0, answer_chars=0, wait_until=0.0)
        try:
            result, parent = await asyncio.to_thread(
                _call_ds, conv["ds_chat_id"], conv.get("ds_parent_id"), prompt, thinking, stream,
                search=search,
            )
        except StopRun:
            raise
        except AuthenticationError as e:
            require_deepseek_auth()
            raise RuntimeError(AUTH_HINT + f"（{e}）") from e
        except RateLimitError as e:
            rests += 1
            if rests > MAX_REST_RETRIES:
                raise RuntimeError(f"DeepSeek 持續限流，已休息重試 {MAX_REST_RETRIES} 次仍失敗：{e}") from e
            wait = REST_WAITS[min(rests - 1, len(REST_WAITS) - 1)]
            stream.update(phase="rest", wait_until=time.time() + wait, rest_count=rests)
            log.warning("DeepSeek 流量限制（%s），休息 %d 秒後重試（第 %d 次）", e, wait, rests)
            await asyncio.sleep(wait)
            continue
        except ChatError as e:
            attempt += 1
            if attempt >= MAX_ATTEMPTS:
                raise RuntimeError(f"DeepSeek 暫時無法回應（已嘗試 {attempt} 次）：{e}") from e
            wait = RETRY_BASE_WAIT * attempt
            stream.update(phase="waiting", wait_until=time.time() + wait)
            log.warning("DeepSeek 請求失敗（%s），%d 秒後重試", e, wait)
            await asyncio.sleep(wait)
            continue
        conv["ds_parent_id"] = parent                 # 持久化，重啟後仍能接續對話
        if not result.text.strip():
            raise RuntimeError("AI 回應內容為空")
        stream["search_count"] = stream.get("search_count", 0) + getattr(result, "search_count", 0)
        return result.text, result.thinking


def render_prompt() -> str:
    """把 prompt.txt 中需要動態填入的部分（工作根目錄實際路徑）用 Python 替換。"""
    root = str(ACTIVE_ROOT) if ACTIVE_ROOT else "（尚未設定）"
    counts = folder_meta(ACTIVE_ROOT) if ACTIVE_ROOT else {"file": 0, "folder": 0}
    return (PROMPT_TEMPLATE.replace(ROOT_PLACEHOLDER, root)
            .replace(ROOT_FILE_PLACEHOLDER, str(counts["file"]))
            .replace(ROOT_FOLDER_PLACEHOLDER, str(counts["folder"])))


def build_first_message(text: str) -> str:
    """DeepSeek 網頁版沒有 system 角色，所以規則放在新對話的第一則 user 訊息中。"""
    return f"{render_prompt()}\n\n這次用戶的要求:\n\"\"\"\n{text}\n\"\"\""


def build_unreturned_warning(stmts: list[str]) -> str:
    """讀取類 API 沒有接住回傳值時，提醒 AI 確認是否真的不需要結果。"""
    lines = [f"- {st[:200]}" for st in stmts]
    return UNRETURNED_HEADER + "\n".join(lines) + "\n" + UNRETURNED_TAIL


def build_feedback(returns: list, errors: list, skipped: list[str] | None = None) -> str:
    parts = []
    if returns:
        blocks = [f"return {i}:\n- 來源: RETURN {name}\n- 回傳值:\n{dump(val)}"
                  for i, (name, val) in enumerate(returns, 1)]
        parts.append("回傳結果如下:\n" + "\n".join(blocks))
    if errors:
        parts.append("執行時發生以下錯誤:\n" + "\n".join(f"- {e}" for e in errors)
                     + "\n以上操作未成功，請修正後重試，或告知用戶。")
    if skipped:                                # 區塊因錯誤中止：明確列出沒有執行的語句
        parts.append("因為上述錯誤，同一個 // API 區塊中以下語句沒有執行（它們沒有生效，請勿假設已完成）:\n"
                     + "\n".join(f"- {s}" for s in skipped))
    parts.append("請根據以上結果繼續完成用戶的任務。")
    return "\n\n".join(parts)


# ══════════════════════ 對話執行迴圈 ══════════════════════
async def run_turn(cid: str, text: str, thinking: bool, search: bool = False) -> None:
    conv = get_conv(cid)
    rt = RUNTIME[cid]
    ctx: Ctx = rt["ctx"]
    ctx.needs_approval = needs_approval          # 每個 API 執行前依目前的權限設定判斷
    stream: dict = rt["stream"]
    stream["search"] = search
    turn: dict = {"type": "assistant", "steps": [], "running": True, "end": "", "thinking": thinking,
                  "search": search, "searched": 0}
    conv["turns"].append({"type": "user", "text": text})
    conv["turns"].append(turn)
    if conv["title"] == "新對話":
        conv["title"] = " ".join(text.split())[:TITLE_LEN] or "新對話"
    save_conv(conv)

    def emit(kind: str, title: str, status: str = "ok", detail: str = "") -> dict:
        step = {"kind": kind, "text": title, "raw": "", "status": status, "detail": detail, "output": []}
        turn["steps"].append(step)
        save_conv(conv)
        return step

    def add_thinking(content: str) -> None:
        turn["steps"].append({"kind": "think", "text": "思考過程", "raw": "", "status": "ok",
                              "detail": "", "output": [], "thinking": content})
        save_conv(conv)

    async def approve(step: dict) -> bool:
        fut = asyncio.get_running_loop().create_future()
        rt["approval"] = fut
        try:
            return await fut
        finally:
            rt["approval"] = None

    end_label = ""
    format_fails = 0
    unreturned_warns = 0                       # 本回合已提醒過幾次未接住的讀取結果
    outgoing = text                            # 本回合要送給 AI 的內容
    try:
        if not conv.get("ds_chat_id"):         # 新對話：建立 DeepSeek 會話，並附上規則
            try:
                conv["ds_chat_id"] = await asyncio.to_thread(ds_create_session)
            except AuthenticationError as e:
                require_deepseek_auth()
                emit("info", AUTH_HINT + f"（{e}）", "error")
                return
            conv["ds_parent_id"] = None
            outgoing = build_first_message(text)
            save_conv(conv)

        for _ in range(MAX_ROUNDS):
            try:
                raw_answer, raw_thinking = await ask_ai(conv, outgoing, thinking, stream, search=search)
            except StopRun:
                raise
            except Exception as e:  # noqa: BLE001
                log.error("呼叫 AI 失敗：%s", e)
                emit("info", f"無法取得 AI 的回應：{e}", "error")
                break

            if raw_thinking:                   # 思考過程只用於顯示，不參與格式解析
                add_thinking(raw_thinking)

            raw = normalize_ai_output(raw_answer)
            parsed = parse_ai_output(raw)
            log.debug("解析結果：%s", "格式錯誤" if parsed is None else f"結束={parsed.end} 區塊數={len(parsed.items)}")
            if parsed is None:
                format_fails += 1
                if format_fails > MAX_FORMAT_RETRIES:
                    log.error("AI 輸出格式錯誤：\n%s", raw)
                    emit("info", "AI 輸出格式錯誤，請稍後再試", "error")
                    break
                outgoing = FORMAT_FIX_MSG
                continue

            returns: list = []
            errors: list = []
            denied: list[str] = []
            skipped: list[str] = []            # 因用戶拒絕而未執行
            err_skipped: list[str] = []        # 因 API 錯誤而中止、未執行
            for kind, body in parsed.items:
                if kind == "response":
                    emit("response", body)
                    continue
                if denied:                        # 前面已有拒絕：後續 API 不執行，列為未執行
                    skipped += split_statements(body)
                    continue
                res = await run_block(ctx, body, emit, approve)
                returns += res.returns
                errors += res.errors
                denied += res.denied
                if res.denied:
                    skipped += res.skipped
                else:
                    err_skipped += res.skipped

            end_label = parsed.end
            # 讀取類 API 的結果沒有接住：自動提醒 AI（交給用戶決定時不自動回應，故不提醒）
            unreturned = [st for kind, body in parsed.items if kind == "api"
                          for st in find_unreturned_reads(body)]
            warn = ""
            if unreturned and end_label != "等待用戶請求" and unreturned_warns < MAX_UNRETURNED_WARNS:
                unreturned_warns += 1
                warn = build_unreturned_warning(unreturned)
            if denied:                             # 用戶拒絕：一定回報 AI
                feedback = build_denial(denied, skipped)
                if returns or errors:
                    feedback += "\n\n" + build_feedback(returns, errors, err_skipped)
            elif errors:                           # 任何 API 錯誤（拒絕以外，如檔案已存在）一律回報 AI
                feedback = build_feedback(returns, errors, err_skipped)
            elif end_label == "等待用戶請求":       # 交給用戶決定，不自動回應
                break
            elif returns:
                feedback = build_feedback(returns, errors)
            elif end_label == "等待回傳結果":
                feedback = NO_RETURN_MSG
            elif warn:                             # 任務已完成，但有讀取結果沒接住：仍需回報 AI 警告
                feedback = ""
            else:
                break                              # 任務已完成，且沒有需要回傳的內容
            if warn:
                feedback = warn + ("\n\n" + feedback if feedback else "")
            log.debug("回送 AI 的訊息:\n%s", feedback)
            outgoing = feedback
        else:
            emit("info", "任務已暫停，請再發送一次訊息繼續", "ok")
    except (StopRun, asyncio.CancelledError):
        emit("info", "已停止回覆", "error")
    except Exception as e:  # noqa: BLE001
        log.exception("對話執行時發生未預期錯誤")
        emit("info", f"執行時發生未預期錯誤：{e}", "error")
    finally:
        stream.update(phase="idle", wait_until=0.0)
        turn["running"] = False
        turn["searched"] = stream.get("search_count", 0)
        turn["end"] = end_label
        conv["updated"] = now()
        rt["task"] = None
        save_conv(conv)


# ══════════════════════ Web ══════════════════════
app = FastAPI(title="AI Agent")


class SelectBody(BaseModel):
    path: str


class SendBody(BaseModel):
    text: str
    thinking: bool = False
    search: bool = False


class ApproveBody(BaseModel):
    ok: bool


class TokenBody(BaseModel):
    token: str


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return HTML_PAGE


@app.get("/api/state")
async def state() -> dict:
    return {"root": str(ACTIVE_ROOT) if ACTIVE_ROOT else None, "recent": load_recent(),
            "debug": DEBUG_MODE, "permission": PERMISSION,
            "auth_required": AUTH_REQUIRED, "sign_in_url": SIGN_IN_URL}


@app.post("/api/auth/token")
async def set_auth_token(body: TokenBody) -> dict:
    token = body.token.strip().strip('"')
    if not token:
        raise HTTPException(400, "Token 不可為空")
    if len(token) > 8192 or "\n" in token or "\r" in token:
        raise HTTPException(400, "Token 格式不正確")
    try:
        await asyncio.to_thread(save_deepseek_token, token)
    except Exception as e:  # noqa: BLE001
        log.exception("儲存 DeepSeek Token 失敗")
        raise HTTPException(500, f"無法儲存 Token 至 {ENV_FILE}：{e}") from e
    return {"ok": True, "auth_required": False}


class PermissionBody(BaseModel):
    mode: str


@app.post("/api/permission")
async def set_permission(body: PermissionBody) -> dict:
    if body.mode not in PERMISSION_MODES:
        raise HTTPException(400, "權限模式不正確")
    save_permission(body.mode)
    return {"ok": True, "permission": PERMISSION}


@app.get("/api/logs")
async def read_logs() -> dict:
    if not DEBUG_MODE:
        raise HTTPException(404, "未開啟 Debug 模式")
    return {"text": "\n".join(RING.buf)}


@app.post("/api/select")
async def select_root(body: SelectBody) -> dict:
    p = Path(body.path.strip().strip('"')).expanduser()
    if not p.is_dir():
        raise HTTPException(400, f"找不到資料夾：{p}")
    root = p.resolve()
    set_root(root)
    # 首次選擇或切換根目錄都直接在目前伺服器載入，不重新啟動。
    return {"ok": True}


@app.post("/api/switch")
async def switch_root() -> dict:
    set_root(None)
    return {"ok": True}


@app.get("/api/conversations")
async def list_convs() -> list:
    require_root()
    items = []
    for f in conv_dir().glob("*.json"):
        c = get_conv(f.stem)
        items.append({"id": c["id"], "title": c["title"], "updated": c["updated"]})
    return sorted(items, key=lambda x: x["updated"], reverse=True)


@app.post("/api/conversations")
async def create_conv() -> dict:
    require_root()
    cid = uuid.uuid4().hex[:12]
    conv = {"id": cid, "title": "新對話", "created": now(), "updated": now(),
            "ds_chat_id": None, "ds_parent_id": None, "turns": []}
    CACHE[cid] = conv
    save_conv(conv)
    return {"id": cid}


@app.get("/api/conversations/{cid}")
async def read_conv(cid: str) -> dict:
    require_root()
    conv = get_conv(cid)
    rt = RUNTIME.get(cid) or {}
    task = rt.get("task")
    running = bool(task and not task.done())
    stream = None
    if running and rt.get("stream") is not None:
        stream = {k: v for k, v in rt["stream"].items() if k != "cancel"}
    return {"conv": conv, "running": running, "stream": stream,
            "auth_required": AUTH_REQUIRED}


@app.delete("/api/conversations/{cid}")
async def delete_conv(cid: str) -> dict:
    require_root()
    check_id(cid)
    rt = RUNTIME.pop(cid, None)
    if rt:
        cancel_task(rt)
        if rt.get("ctx") is not None:
            rt["ctx"].close()
    try:
        ds_id = get_conv(cid).get("ds_chat_id")
    except HTTPException:
        ds_id = None
    if ds_id:
        ds_delete_session(ds_id)
    CACHE.pop(cid, None)
    (conv_dir() / f"{cid}.json").unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/conversations/{cid}/send")
async def send_message(cid: str, body: SendBody) -> dict:
    require_root()
    get_conv(cid)
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "內容不可為空")
    rt = RUNTIME.setdefault(cid, {"task": None, "approval": None, "ctx": None, "stream": None})
    if rt["task"] is not None and not rt["task"].done():
        raise HTTPException(409, "AI 正在回應中")
    if rt["ctx"] is None:
        rt["ctx"] = Ctx(root=ACTIVE_ROOT)
    rt["stream"] = new_stream_state()
    log.debug("用戶訊息（對話 %s，思考模式 %s，網頁搜尋 %s）：%s", cid, body.thinking, body.search, text[:500])
    rt["task"] = asyncio.create_task(run_turn(cid, text, body.thinking, body.search))
    return {"ok": True}


@app.post("/api/conversations/{cid}/approve")
async def approve_action(cid: str, body: ApproveBody) -> dict:
    fut = (RUNTIME.get(cid) or {}).get("approval")
    if fut is None or fut.done():
        raise HTTPException(409, "目前沒有待確認的操作")
    fut.set_result(bool(body.ok))
    return {"ok": True}


@app.post("/api/conversations/{cid}/stop")
async def stop_run(cid: str) -> dict:
    rt = RUNTIME.get(cid) or {}
    if rt.get("stream") is not None:
        rt["stream"]["cancel"] = True          # 讓背景串流在下一個片段就中止
    cancel_task(rt)
    return {"ok": True}


FOLDER_PICK_SCRIPT = """
import sys
import tkinter as tk
from tkinter import filedialog
root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
path = filedialog.askdirectory(title="選擇工作根目錄")
root.destroy()
sys.stdout.buffer.write((path or "").encode("utf-8"))
"""


@app.post("/api/browse")
async def browse_folder() -> dict:
    def pick() -> tuple[str, str]:
        _, out, err, timed_out = capture_process(
            local[sys.executable][("-c", FOLDER_PICK_SCRIPT)],
            timeout=900, stdin=None, stdout=PIPE, stderr=PIPE,
        )
        if timed_out:
            raise HTTPException(500, "無法開啟資料夾選擇視窗：逾時")
        return (out or b"").decode("utf-8", "replace").strip(), (err or b"").decode("utf-8", "replace").strip()

    path, err = await asyncio.to_thread(pick)
    if not path and err:
        raise HTTPException(500, "無法開啟資料夾選擇視窗：" + err[-300:])
    return {"path": path or None}


# ══════════════════════ 前端 ══════════════════════
HTML_PAGE = r"""<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI Agent</title>
<script src="https://cdn.jsdelivr.net/npm/marked@12.0.2/marked.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/dompurify@3.1.6/dist/purify.min.js"></script>
<style>
*{box-sizing:border-box}
html,body{margin:0;height:100%;font-family:system-ui,"Microsoft JhengHei","Noto Sans TC",sans-serif;background:#f7f7f8;color:#202123}
.hidden{display:none!important}
.muted{color:#8e8ea0}
button{font:inherit;cursor:pointer;border:1px solid #d0d0d0;background:#fff;border-radius:10px;padding:7px 14px;color:inherit}
button.primary{background:#10a37f;border-color:#10a37f;color:#fff}
button.danger{color:#c0392b}
#picker{display:flex;align-items:center;justify-content:center;height:100%}
#authPanel{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;padding:20px;background:rgba(20,22,28,.58);z-index:30}
.auth-card{width:min(520px,94vw)}
.auth-card p{line-height:1.6;font-size:14px;color:#666}
.auth-card a{display:inline-block;margin:0 0 14px;color:#0b8f6f}
.auth-card input{width:100%;padding:12px;border:1px solid #d0d0d0;border-radius:9px;font:inherit;margin:6px 0 12px}
.card{background:#fff;border:1px solid #e5e5e5;border-radius:14px;padding:28px;width:min(580px,92vw);box-shadow:0 4px 18px rgba(0,0,0,.05)}
h1{font-size:20px;margin:0 0 16px}
.recent{list-style:none;padding:0;margin:0 0 18px}
.recent li{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:10px 12px;border:1px solid #eee;border-radius:10px;margin-bottom:8px}
.recent code{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:13px}
.big{width:100%;padding:12px;font-size:15px}
#chat{display:flex;height:100%}
aside{width:260px;background:#202123;color:#ececf1;display:flex;flex-direction:column;padding:10px;flex-shrink:0}
aside .new{background:transparent;color:#fff;border:1px solid #4d4f57;width:100%;margin-bottom:10px}
#convs{flex:1;overflow:auto}
.conv{display:flex;align-items:center;justify-content:space-between;padding:9px 10px;border-radius:8px;cursor:pointer;gap:6px}
.conv:hover{background:#2a2b32}.conv.on{background:#343541}
.conv span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.conv .del{opacity:.5;background:none;border:0;color:#ececf1;padding:0 4px}
.conv .del:hover{opacity:1}
.rootbox{font-size:12px;opacity:.85;border-top:1px solid #3a3b42;padding-top:10px;margin-top:8px;word-break:break-all}
.rootbox button{margin-top:6px;background:transparent;color:#ececf1;border-color:#4d4f57;padding:4px 10px;font-size:12px}
main{flex:1;display:flex;flex-direction:column;min-width:0}
header{padding:12px 20px;border-bottom:1px solid #e5e5e5;background:#fff;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#msgs{flex:1;overflow:auto;padding:20px 0}
.wrap{max-width:820px;margin:0 auto;padding:0 16px}
.user{display:flex;justify-content:flex-end;margin:12px 0}
.user .bubble{background:#ececf1;padding:10px 14px;border-radius:16px;max-width:80%;word-break:break-word}
.ai{margin:14px 0}
.ai .text{word-break:break-word;line-height:1.65;margin:6px 0}
details.chain{border:1px solid #e5e5e5;border-radius:10px;background:#fff;margin:8px 0;padding:6px 10px}
details.chain>summary{cursor:pointer;color:#6e6e80;font-size:13px}
.chain-summary-success{color:#10a37f;font-weight:600}
.chain-summary-failed{color:#c0392b;font-weight:600}
details.step{margin:6px 0;font-size:13px;border-left:3px solid #ccc;padding-left:8px}
details.step.ok{border-color:#10a37f}
details.step.error{border-color:#c0392b}
details.step.pending{border-color:#e67e22}
details.step.denied{border-color:#888}
details.step summary{cursor:pointer;font-family:Consolas,monospace;word-break:break-all}
details.think{border:1px dashed #b9cdc4;border-radius:10px;background:#f7fbf9;margin:8px 0;padding:6px 10px;font-size:13px}
details.think>summary{cursor:pointer;color:#4f7a68}
.thinkbody{white-space:pre-wrap;word-break:break-word;color:#555;margin-top:6px;max-height:360px;overflow:auto;line-height:1.5}
pre{background:#f4f4f6;padding:8px;border-radius:8px;white-space:pre-wrap;word-break:break-word;font-size:12px;max-height:320px;overflow:auto}
.ask{display:flex;gap:8px;margin:8px 0}
.status{color:#6e6e80;font-size:13px;margin:6px 0}
.empty{color:#8e8ea0;text-align:center;margin-top:20vh}
footer{padding:12px 16px 18px}
.modes{max-width:820px;margin:0 auto 8px;display:flex;gap:8px}
.modes button{padding:5px 12px;font-size:13px;border-radius:999px}
.modes button.on{background:#10a37f;border-color:#10a37f;color:#fff}
.modes .sep{width:1px;background:#d9d9d9;margin:0 4px}
.anim{white-space:pre-wrap;word-break:break-word;line-height:1.65;margin:6px 0}
button{transition:background .15s,color .15s,border-color .15s,box-shadow .15s}
button:disabled{opacity:.5;cursor:default}
.ask button.primary:hover:not(:disabled){background:#0b8f6f;border-color:#0b8f6f;color:#fff;box-shadow:0 0 0 3px rgba(16,163,127,.2)}
.ask button.danger:hover:not(:disabled){background:#c0392b;border-color:#c0392b;color:#fff;box-shadow:0 0 0 3px rgba(192,57,43,.18)}
.rawbox{margin:6px 0;font-size:12px}
.rawbox>summary{cursor:pointer;color:#6e6e80}
.modes .perm.on{background:#202123;border-color:#202123;color:#fff}
.composer{max-width:820px;margin:0 auto;display:flex;gap:8px;align-items:flex-end;background:#fff;border:1px solid #d9d9d9;border-radius:14px;padding:8px}
.composer textarea{flex:1;border:0;outline:0;resize:none;line-height:1.5;padding:6px;background:transparent;font:inherit;overflow-y:hidden}
.md>:first-child{margin-top:0}.md>:last-child{margin-bottom:0}
.md p{margin:.45em 0}.md ul,.md ol{padding-left:22px;margin:.4em 0}
.md code{background:#f1f1f4;padding:1px 5px;border-radius:5px;font-family:Consolas,monospace;font-size:.92em}
.md pre code{background:none;padding:0}
.md blockquote{border-left:3px solid #ccc;margin:6px 0;padding-left:10px;color:#555}
.md table{border-collapse:collapse;margin:6px 0}.md th,.md td{border:1px solid #ddd;padding:4px 8px}
.md img{max-width:100%}
#logPanel{position:fixed;left:270px;right:12px;bottom:12px;height:45vh;background:#0f1115;color:#d6deeb;border-radius:12px;display:flex;flex-direction:column;z-index:10;box-shadow:0 8px 28px rgba(0,0,0,.35)}
#logPanel pre{flex:1;margin:0;background:transparent;color:#d6deeb;max-height:none;overflow:auto;font-size:12px;padding:10px 14px;border-radius:0}
.logbar{display:flex;justify-content:space-between;align-items:center;padding:8px 12px;color:#aab;font-size:13px;border-bottom:1px solid #222}
.logbar button{background:transparent;color:#ccd;border-color:#444;padding:3px 10px;font-size:12px}
</style>
</head>
<body>

<div id="picker" class="hidden">
  <div class="card">
    <h1>選擇工作根目錄</h1>
    <ul id="recent" class="recent"></ul>
    <button class="primary big" id="browseBtn">📁 選擇資料夾…</button>
  </div>
</div>

<div id="chat" class="hidden">
  <aside>
    <button class="new" id="newBtn">＋ 新對話</button>
    <div id="convs"></div>
    <div class="rootbox"><div id="rootTxt"></div><button id="switchBtn">切換工作目錄</button></div>
    <button class="new hidden" id="logBtn" style="margin-top:10px">🐞 除錯日誌</button>
  </aside>
  <main>
    <header id="title">AI Agent</header>
    <div id="msgs"><div class="wrap" id="feed"></div><div class="wrap" id="live"></div></div>
    <footer>
      <div class="modes">
        <button class="mode" id="thinkBtn" title="開啟後先輸出推理過程再回答，較慢但較精準；關閉則直接回答">🧠 思考模式：關</button>
        <button class="mode" id="searchBtn" title="開啟後 AI 可搜尋網頁取得最新資訊，並顯示搜尋了幾個網頁">🌐 網頁搜尋：關</button>
        <span class="sep"></span>
        <button class="perm" data-perm="ask_all" title="每個 API 執行前都要你確認">🛡️ 所有動作詢問</button>
        <button class="perm" data-perm="ask_danger" title="AI 自行標註為危險的動作，以及刪除、PowerShell、程序、寄信 / 下載等危險動作需要確認">⚠️ 危險動作詢問</button>
        <button class="perm" data-perm="allow_all" title="所有 API 直接執行，不再詢問">✅ 全部允許</button>
      </div>
      <div class="composer">
        <textarea id="input" rows="1" placeholder="輸入你的需求（Enter 送出，Shift+Enter 換行）"></textarea>
        <button class="primary" id="sendBtn">送出</button>
      </div>
    </footer>
  </main>
</div>

<div id="authPanel" class="hidden">
  <div class="card auth-card">
    <h1>連線至 DeepSeek</h1>
    <p>目前沒有可用的登入憑證。請先登入 DeepSeek，再將網頁版 userToken 貼到下方。儲存後會寫入程式所在目錄的 .env。</p>
    <a href="https://chat.deepseek.com/sign_in" target="_blank" rel="noopener">開啟 DeepSeek 登入頁 ↗</a>
    <label for="tokenInput">DeepSeek userToken</label>
    <input id="tokenInput" type="password" autocomplete="off" spellcheck="false" placeholder="貼上 userToken">
    <button class="primary big" id="saveTokenBtn">儲存 Token 並繼續</button>
  </div>
</div>

<div id="logPanel" class="hidden">
  <div class="logbar"><span>除錯日誌（Debug 模式）</span><button id="logClose">關閉</button></div>
  <pre id="logText"></pre>
</div>

<script>
let ROOT = null, CUR = null, RUNNING = false, TIMER = null;
let AUTH_REQUIRED_UI = false;
let THINK = localStorage.getItem("agentThink") === "1";   // 思考模式開關（記住上次選擇）
let SEARCH = localStorage.getItem("agentSearch") === "1"; // 網頁搜尋開關（記住上次選擇）
let PERM = "ask_danger";
const OPEN = {};              // 使用者展開/收合的狀態（輪詢時保留）
const WAS_PENDING = {};       // 曾經等待確認的步驟：確認後自動收合
const ANIM = {};              // 逐字輸出動畫狀態：key → {text, shown, done, timer}
let INIT = false;             // 剛開啟對話：既有回覆直接顯示，不播放動畫
let LAST_FEED = "", LAST_CONVS = "";
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
// Markdown + 白名單 HTML；<bold> 視為 <b>；未載入函式庫時退回純文字
function md(src) {
  const text = String(src ?? "").replace(/<\/?bold>/gi, t => t.replace(/bold/i, "b"));
  if (window.marked && window.DOMPurify) {
    const html = marked.parse(text, {breaks: true, gfm: true});
    return DOMPurify.sanitize(html, {ADD_TAGS: ["details", "summary", "mark", "kbd", "sub", "sup"], ADD_ATTR: ["open"]});
  }
  return esc(text).replace(/\n/g, "<br>");
}
const ICON = {ok:"✓", error:"✗", running:"⋯", pending:"❓", denied:"⛔"};

async function call(url, method = "GET", body) {
  const r = await fetch(url, {method, headers: {"Content-Type": "application/json"}, body: body ? JSON.stringify(body) : undefined});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof j.detail === "string" ? j.detail : "操作失敗");
  return j;
}

/* ── 權限與思考模式 ── */
function setPermUI() {
  document.querySelectorAll(".perm").forEach(b => b.classList.toggle("on", b.dataset.perm === PERM));
}
/* 切換到較寬鬆的權限時，需要用戶連續確認兩次。 */
const PERM_WARN = {
  allow_all: [
    "⚠️ 全部允許：所有 API 都會直接執行，不再詢問。\n\n包括 AI 自行標註為危險（@）的動作，以及刪除檔案、PowerShell、結束程序、寄信 / 下載等動作，都會直接執行。\n\n確定要開啟「全部允許」嗎？",
    "再次確認：開啟「全部允許」後，AI 可以不經你同意刪除檔案、執行 PowerShell 指令、結束程序或寄出郵件。\n\n請確認工作資料夾與請求內容可信，然後再按「確定」。",
  ],
  ask_danger: [
    "⚠️ 危險動作詢問：AI 自行標註為危險的動作，以及刪除、PowerShell、程序、寄信 / 下載等動作，仍會先詢問你。\n\n確定要切換到「危險動作詢問」嗎？",
    "再次確認：切換後，其他一般動作（例如讀取、建立、修改檔案）會直接執行，不再詢問。\n\n確定要切換嗎？",
  ],
};
async function setPerm(mode) {
  if (mode !== PERM && PERM_WARN[mode]) {
    const [first, second] = PERM_WARN[mode];
    if (!confirm(first) || !confirm(second)) { setPermUI(); return; }
  }
  try {
    const r = await call("/api/permission", "POST", {mode});
    PERM = r.permission;
    setPermUI();
  } catch (e) { alert(e.message); }
}
function setThink(v) {
  THINK = !!v;
  localStorage.setItem("agentThink", THINK ? "1" : "0");
  paintModes();
}
function setSearch(v) {
  SEARCH = !!v;
  localStorage.setItem("agentSearch", SEARCH ? "1" : "0");
  paintModes();
}
function paintModes() {
  const t = $("thinkBtn"), s = $("searchBtn");
  t.classList.toggle("on", THINK);
  t.textContent = `🧠 思考模式：${THINK ? "開" : "關"}`;
  s.classList.toggle("on", SEARCH);
  s.textContent = `🌐 網頁搜尋：${SEARCH ? "開" : "關"}`;
}

/* ── 展開狀態：等待確認時展開；確認後自動收合 ── */
function openFor(k, pendingNow) {
  if (pendingNow) {
    WAS_PENDING[k] = true;
    return (k in OPEN) ? OPEN[k] : true;
  }
  if (WAS_PENDING[k]) { delete WAS_PENDING[k]; delete OPEN[k]; return false; }
  return (k in OPEN) ? OPEN[k] : false;
}

/* ── DeepSeek 登入 ── */
function setAuthUI(required) {
  AUTH_REQUIRED_UI = !!required;
  $("authPanel").classList.toggle("hidden", !AUTH_REQUIRED_UI);
  if (AUTH_REQUIRED_UI) setTimeout(() => $("tokenInput").focus(), 0);
}
async function saveToken() {
  const input = $("tokenInput"), btn = $("saveTokenBtn");
  const token = input.value.trim();
  if (!token) { input.focus(); return alert("請先貼上 DeepSeek userToken"); }
  btn.disabled = true; btn.textContent = "儲存中…";
  try {
    await call("/api/auth/token", "POST", {token});
    input.value = "";
    setAuthUI(false);
    alert("Token 已保存到程式目錄的 .env");
    if (CUR) tick().catch(() => {});
    $("input").focus();
  } catch (e) { alert(e.message); input.focus(); }
  finally { btn.disabled = false; btn.textContent = "儲存 Token 並繼續"; }
}

/* ── 工作目錄 ── */
async function boot() {
  const st = await call("/api/state");
  ROOT = st.root;
  setAuthUI(st.auth_required);
  $("logBtn").classList.toggle("hidden", !st.debug);
  PERM = st.permission || "ask_danger";
  setPermUI();
  if (!ROOT) {
    stopPoll(); CUR = null;
    $("chat").classList.add("hidden");
    $("picker").classList.remove("hidden");
    $("recent").innerHTML = st.recent.length
      ? st.recent.map(p => `<li><code title="${esc(p)}">${esc(p)}</code><button class="primary" data-p="${esc(p)}">快速進入</button></li>`).join("")
      : '<li class="muted">尚無紀錄，請點擊上方按鈕選擇資料夾</li>';
    return;
  }
  $("picker").classList.add("hidden");
  $("chat").classList.remove("hidden");
  $("rootTxt").textContent = ROOT;
  await loadConvs();
}

async function choose(p) {
  if (!p || !p.trim()) return;
  try {
    await call("/api/select", "POST", {path: p.trim()});
    await boot();
  } catch (e) { alert(e.message); }
}

/* ── 對話列表（內容沒變就不重建，避免點擊被吃掉） ── */
async function loadConvs() {
  const list = await call("/api/conversations");
  const html = list.map(c =>
    `<div class="conv ${c.id === CUR ? "on" : ""}" data-id="${esc(c.id)}"><span>${esc(c.title)}</span><button class="del" title="刪除">✕</button></div>`
  ).join("");
  if (html !== LAST_CONVS) { LAST_CONVS = html; $("convs").innerHTML = html; }
  if (!CUR) {
    if (list.length) await openConv(list[0].id);
    else { $("feed").innerHTML = '<div class="empty">按「＋ 新對話」開始</div>'; $("title").textContent = "AI Agent"; }
  }
}

async function openConv(id) {
  CUR = id; LAST_FEED = ""; INIT = true;
  for (const k of Object.keys(OPEN)) delete OPEN[k];
  for (const k of Object.keys(WAS_PENDING)) delete WAS_PENDING[k];
  for (const k of Object.keys(ANIM)) { if (ANIM[k].timer) clearInterval(ANIM[k].timer); delete ANIM[k]; }
  stopPoll();
  await tick();
  document.querySelectorAll(".conv").forEach(el => el.classList.toggle("on", el.dataset.id === id));
}

async function newConv() {
  const c = await call("/api/conversations", "POST", {});
  await openConv(c.id);
  await loadConvs();
}

/* ── 輪詢與渲染 ── */
async function tick() {
  if (!CUR) return;
  const id = CUR;
  const d = await call(`/api/conversations/${id}`);
  if (CUR !== id) return;
  RUNNING = d.running;
  setAuthUI(d.auth_required);
  render(d.conv, d.stream);
  INIT = false;
  $("sendBtn").disabled = false;
  $("sendBtn").textContent = RUNNING ? "停止" : "送出";
  if (RUNNING) startPoll();
  else { stopPoll(); await loadConvs(); }
}
function startPoll() { if (!TIMER) TIMER = setInterval(() => tick().catch(() => {}), 700); }
function stopPoll() { if (TIMER) { clearInterval(TIMER); TIMER = null; } }

function render(conv, stream) {
  $("title").textContent = conv.title || "新對話";
  const box = $("msgs");
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 80;
  let html = "";
  conv.turns.forEach((t, ti) => {
    html += t.type === "user" ? `<div class="user"><div class="bubble md">${md(t.text)}</div></div>` : renderTurn(t, ti);
  });
  html = html || '<div class="empty">輸入需求開始對話</div>';
  // 內容沒有變化就不重建 DOM：否則按鈕會在點擊途中被替換，點擊會失效
  if (html !== LAST_FEED) {
    LAST_FEED = html;
    $("feed").innerHTML = html;
    startAnimations();
  }
  // 狀態列獨立更新
  const pending = conv.turns.some(t => t.running && t.steps.some(s => s.status === "pending"));
  $("live").innerHTML = RUNNING
    ? (pending ? `<div class="status">❓ 等待你確認上方的操作</div>` : liveHtml(stream))
    : "";
  if (atBottom) box.scrollTop = box.scrollHeight;
}

// 內部步驟（設定變數、回傳變數）成功時不顯示
function visibleStep(s) {
  return !((s.kind === "define" || s.kind === "return") && s.status === "ok");
}

// 生成中的狀態列
function liveHtml(st) {
  if (!st) return `<div class="status">✍️ 正在生成回覆，輸出: 0 字元 | 思考: 0 字元</div>`;
  const left = st.wait_until ? Math.ceil(st.wait_until - Date.now() / 1000) : 0;
  if (st.phase === "rest" && left > 0)
    return `<div class="status">😴 DeepSeek 提示發送過於頻繁，AI 休息中，${left} 秒後自動重試（第 ${st.rest_count} 次）</div>`;
  if (st.phase === "waiting" && left > 0)
    return `<div class="status">⏳ DeepSeek 連線暫時失敗，${left} 秒後自動重試</div>`;
  if (st.phase === "pow")
    return `<div class="status">🔐 正在計算請求驗證（PoW），大約需要0.5秒…</div>`;
  const searchPart = st.search ? ` | 🔍 已搜尋 ${st.search_count || 0} 個網頁` : "";
  return `<div class="status">✍️ 正在生成回覆，輸出: ${st.answer_chars} 字元 | 思考: ${st.thinking_chars} 字元${searchPart}</div>`;
}

/* ── 逐字輸出動畫 ── */
function responseHtml(k, text) {
  if (!(k in ANIM)) ANIM[k] = {text, shown: INIT ? text.length : 0, done: INIT, timer: null};
  const a = ANIM[k];
  a.text = text;
  if (a.done) return `<div class="text md">${md(text)}</div>`;
  return `<div class="text anim" data-akey="${k}"></div>`;
}
function startAnimations() {
  document.querySelectorAll(".anim[data-akey]").forEach(el => {
    const k = el.dataset.akey, a = ANIM[k];
    if (!a || a.done || a.timer) return;
    a.timer = setInterval(() => animStep(k), 30);
  });
}
function animStep(k) {
  const a = ANIM[k];
  if (!a) return;
  const el = document.querySelector(`[data-akey="${k}"]`);
  const n = a.text.length;
  const step = n > 1500 ? 4 : n > 500 ? 2 : 1;          // 長文加快一點，避免等太久
  a.shown = Math.min(n, a.shown + step);
  if (el) el.textContent = a.text.slice(0, a.shown);
  if (a.shown >= n) {
    clearInterval(a.timer); a.timer = null; a.done = true;
    if (el) { el.classList.remove("anim"); el.classList.add("md"); el.innerHTML = md(a.text); }
  }
}

function renderTurn(t, ti) {
  let out = "", group = [];
  if (t.search && !t.running) out += `<div class="status">🔍 本次已搜尋 ${t.searched || 0} 個網頁</div>`;
  const flush = () => {
    const items = group.filter(x => visibleStep(x.s));
    group = [];
    if (!items.length) return;
    if (items.length === 1) {                 // 只做一件事：直接顯示
      out += stepHtml(items[0].s, `s${ti}-${items[0].si}`);
      return;
    }
    const k = `g${ti}-${items[0].si}`;        // 多件事：收合，展開後逐項顯示
    const pendingNow = items.some(x => x.s.status === "pending");
    const open = openFor(k, pendingNow);
    const running = items.some(x => x.s.status === "running");
    const successCount = items.filter(x => x.s.status === "ok").length;
    const failedCount = items.filter(x => x.s.status === "error" || x.s.status === "denied").length;
    const label = `${running ? "執行中：" : ""}成功 <span class="chain-summary-success">${successCount}</span> 個操作 | 失敗 <span class="chain-summary-failed">${failedCount}</span> 個操作 · 點擊展開`;
    out += `<details class="chain" data-k="${k}" ${open ? "open" : ""}><summary>${label}</summary>` +
           items.map(x => stepHtml(x.s, `s${ti}-${x.si}`)).join("") + `</details>`;
  };
  t.steps.forEach((s, si) => {
    if (s.kind === "response") { flush(); out += responseHtml(`r${ti}-${si}`, s.text); }
    else if (s.kind === "info") { flush(); out += `<div class="text md muted">${md(s.text)}</div>`; }
    else if (s.kind === "think") { flush(); out += thinkHtml(s, `t${ti}-${si}`); }
    else group.push({s, si});
  });
  flush();
  return `<div class="ai">${out}</div>`;
}

// 思考過程：預設收合，內容以純文字顯示
function thinkHtml(s, k) {
  const open = (k in OPEN) ? OPEN[k] : false;
  return `<details class="think" data-k="${k}" ${open ? "open" : ""}><summary>🧠 思考過程（${(s.thinking || "").length} 字元）</summary><div class="thinkbody">${esc(s.thinking || "")}</div></details>`;
}

// 單一步驟：等待確認時只顯示白話說明與按鈕；原始命令要主動展開
function stepHtml(s, k) {
  const pendingNow = s.status === "pending";
  const open = openFor(k, pendingNow);
  const ask = pendingNow
    ? `<div class="ask"><button class="primary" onclick="decide(true, this)">同意執行</button><button class="danger" onclick="decide(false, this)">拒絕</button></div>` : "";
  const rawOpen = OPEN["r-" + k] === true;
  // 無法解析的語句：展開後直接顯示原始語句；其他步驟則收在「查看原始指令」裡
  const raw = !s.raw ? ""
    : s.kind === "error" ? `<div class="muted" style="font-size:12px">原始語句</div><pre>${esc(s.raw)}</pre>`
    : `<details class="rawbox" data-k="r-${k}" ${rawOpen ? "open" : ""}><summary>查看原始指令</summary><pre>${esc(s.raw)}</pre></details>`;
  const out = (s.output && s.output.length) ? `<pre>${esc(s.output.join("\n"))}</pre>` : "";
  const det = s.detail ? `<div class="muted" style="font-size:12px">結果</div><pre>${esc(s.detail)}</pre>` : "";
  return `<details class="step ${s.status}" data-k="${k}" ${open ? "open" : ""}><summary>${ICON[s.status] || "•"} ${esc(s.text)}</summary>${ask}${raw}${out}${det}</details>`;
}

async function decide(ok, btn) {
  if (!CUR) return;
  if (btn) btn.disabled = true;               // 避免連按造成重複送出
  try { await call(`/api/conversations/${CUR}/approve`, "POST", {ok}); }
  catch (e) { console.warn(e.message); }      // 已經處理過（409）時，以下一次畫面為準
  tick().catch(() => {});
}

/* ── 送出 / 停止 ── */
async function send() {
  if (AUTH_REQUIRED_UI) { $("tokenInput").focus(); return; }
  if (RUNNING) return;                        // 執行中不再送出（Enter 不會跳出錯誤）
  if (!CUR) await newConv();
  const text = $("input").value.trim();
  if (!text) return;
  $("input").value = "";
  autosize();
  try {
    await call(`/api/conversations/${CUR}/send`, "POST", {text, thinking: THINK, search: SEARCH});
    RUNNING = true;
    $("sendBtn").textContent = "停止";
    startPoll();
  } catch (e) { alert(e.message); $("input").value = text; autosize(); }
}
async function stopRun() {
  if (!CUR) return;
  $("sendBtn").disabled = true;
  $("sendBtn").textContent = "停止中…";
  try { await call(`/api/conversations/${CUR}/stop`, "POST", {}); }
  catch (e) { console.warn(e.message); }
  tick().catch(() => {});
}

// 輸入框最多顯示三行，超過才出現捲軸
function autosize() {
  const input = $("input");
  input.style.height = "auto";
  const cs = getComputedStyle(input);
  const line = parseFloat(cs.lineHeight) || parseFloat(cs.fontSize) * 1.5;
  const max = line * 3 + parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom);
  input.style.height = Math.min(input.scrollHeight, max) + "px";
  input.style.overflowY = input.scrollHeight > max ? "auto" : "hidden";
}

/* ── 除錯日誌面板 ── */
let LOG_TIMER = null;
async function refreshLogs() {
  const r = await call("/api/logs");
  const box = $("logText");
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  box.textContent = r.text;
  if (atBottom) box.scrollTop = box.scrollHeight;
}
function toggleLogs(show) {
  $("logPanel").classList.toggle("hidden", !show);
  clearInterval(LOG_TIMER); LOG_TIMER = null;
  if (show) { refreshLogs().catch(() => {}); LOG_TIMER = setInterval(() => refreshLogs().catch(() => {}), 1000); }
}

/* ── 事件 ── */
$("input").addEventListener("input", autosize);
$("saveTokenBtn").onclick = () => saveToken();
$("browseBtn").onclick = async () => {
  $("browseBtn").disabled = true;
  try {
    const r = await call("/api/browse", "POST", {});
    if (r.path) await choose(r.path);
  } catch (e) { alert(e.message); }
  finally { $("browseBtn").disabled = false; }
};
$("recent").addEventListener("click", e => { const b = e.target.closest("[data-p]"); if (b) choose(b.dataset.p); });
$("switchBtn").onclick = async () => { await call("/api/switch", "POST", {}); CUR = null; stopPoll(); boot(); };
$("newBtn").onclick = () => newConv().catch(e => alert(e.message));
$("logBtn").onclick = () => toggleLogs(true);
$("logClose").onclick = () => toggleLogs(false);
$("sendBtn").onclick = () => (RUNNING ? stopRun() : send()).catch(e => alert(e.message));
$("thinkBtn").onclick = () => setThink(!THINK);
$("searchBtn").onclick = () => setSearch(!SEARCH);
document.querySelectorAll(".perm").forEach(b => b.onclick = () => setPerm(b.dataset.perm));
paintModes();
$("input").addEventListener("keydown", e => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send().catch(err => alert(err.message)); }
});
$("convs").addEventListener("click", async e => {
  const row = e.target.closest(".conv");
  if (!row) return;
  if (e.target.closest(".del")) {
    e.stopPropagation();
    if (!confirm("確定刪除這個對話？")) return;
    await call(`/api/conversations/${row.dataset.id}`, "DELETE");
    if (CUR === row.dataset.id) { CUR = null; stopPoll(); }
    await loadConvs();
    return;
  }
  await openConv(row.dataset.id);
});
$("feed").addEventListener("toggle", e => {
  const k = e.target.dataset && e.target.dataset.k;
  if (k) OPEN[k] = e.target.open;
}, true);

boot().catch(e => alert(e.message));
</script>
</body>
</html>
"""


# ══════════════════════ 啟動 ══════════════════════
def port_in_use() -> bool:
    try:
        socket.create_connection(("127.0.0.1", PORT), timeout=0.5).close()
        return True
    except OSError:
        return False


if __name__ == "__main__":
    setup_logging(DEBUG_MODE)
    DATA_DIR.mkdir(exist_ok=True)
    url = f"http://127.0.0.1:{PORT}"
    if ARGS:
        root = Path(ARGS[0]).expanduser().resolve()
        if not root.is_dir():
            print(f"[警告] 找不到工作根目錄：{root}，請在網頁中選擇")
        elif port_in_use():
            # 伺服器已在執行（例如另一個 AI.lnk）：切換工作目錄後直接開啟網頁
            httpx.post(f"{url}/api/select", json={"path": str(root)}, timeout=10).raise_for_status()
            print(f"已切換工作根目錄：{root}")
            webbrowser.open(url)
            sys.exit(0)
        else:
            set_root(root)
    print(f"請開啟 {url}" + ("（Debug 模式）" if DEBUG_MODE else ""))
    threading.Timer(1.5, webbrowser.open, args=[url]).start()
    if AUTH_REQUIRED:
        print("尚未設定 DeepSeek 登入憑證，將開啟登入頁；登入後請將 userToken 貼回 AI Agent 網頁。")
        threading.Timer(2.2, lambda: webbrowser.open(SIGN_IN_URL, new=2)).start()
    SERVER = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT,
                                           log_level="debug" if DEBUG_MODE else "warning"))
    SERVER.run()
