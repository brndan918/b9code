r"""AI 可用的 API、AI 輸出解析與任務執行器。

新增 API：在下方寫一個函式並加上 @api("分類.名稱", {參數: 型別}, optional=(...))，
main.py 會透過 import api 自動載入 API_REGISTRY，不需要改其他地方。
同一個名稱可以註冊多種寫法（例如 basic.? 有檔案搜尋與 PowerShell 環境搜尋兩種），
呼叫時依參數自動選出符合的寫法。

參數型別：
  path     路徑：原樣讀取（反斜線不跳脫）；# 代表工作根目錄；可用絕對路徑，但必須在工作根目錄之內
  raw      原樣字串：檔名、程序名稱等
  text     文字：雙引號字串支援 \\n \\t \\" \\\\ 跳脫；多行或含引號時用 @[ID]"…"[ID]@ 區塊（ID 自訂，內容原樣保留）
  pat      搜尋條件："文字" 為原文比對；re"正則" 為正則表達式（反斜線原樣保留）
  int      整數          int*   整數或 "*"          bool   true / false
  any      任意值        list:<型別>  陣列
"""
from __future__ import annotations

import asyncio
import base64
import bisect
import codecs
import ctypes
import json
import logging
import mimetypes
import os
import queue
import re
import secrets
import shlex
import shutil
import smtplib
import subprocess
import tempfile
import threading
import time
import uuid
import webbrowser
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Awaitable, Callable

from plumbum import local

log = logging.getLogger("agent.api")

BASE_DIR = Path(__file__).resolve().parent
PS_EXE = "powershell.exe"
PS_TEST_SCRIPT = BASE_DIR / "test-powershell.ps1"
CREATE_NO_WINDOW = 0x08000000
PS_TIMEOUT = 120
PS_STARTUP_TIMEOUT = 15
MAX_OUTPUT_CHARS = 6000
READ_MAX_CHARS = 12000        # 讀取檔案時單次輸出上限（超過則分段）
MAIL_SMTP_HOST, MAIL_SMTP_PORT = "smtp.gmail.com", 465
ATTR_HIDDEN, ATTR_READONLY, ATTR_INVALID = 0x2, 0x1, 0xFFFFFFFF
BAD_NAME_RE = re.compile(r'[\\/:*?"<>|]')
LINE_RE = re.compile(r"[^\n]*\n|[^\n]+")
VAR_RE = re.compile(r"^([A-Za-z_]\w*)((?:\.\w+|\[\d+\])*)$")
TOKEN_RE = re.compile(r"\.(\w+)|\[(\d+)\]")
KW_RE = re.compile(r"^([A-Za-z_]\w*)\s*=(?!=)\s*([\s\S]*)$")
# 官方寫法：API.xxx(...)；危險操作標記為 @[API.xxx(...)]；可接在 DEFINE 變數 = 之後
CALL_RE = re.compile(
    r"^(?:(?i:DEFINE)\s+([A-Za-z_]\w*)\s*=\s*)?(@\[\s*)?API\.([^(\s\]]+)\s*\((.*)\)(?(2)\s*\]|)\s*$",
    re.S,
)
BAD_MARK_RE = re.compile(r"^(?:(?i:DEFINE)\s+[A-Za-z_]\w*\s*=\s*)?@API\.", re.I)
DEFINE_RE = re.compile(r"^(?:@)?\s*(?i:DEFINE)\s+([A-Za-z_]\w*)\s*=\s*([\s\S]*)$")
RETURN_RE = re.compile(r"^(?i:RETURN)\s+([\s\S]+?)\s*$")
HEADER = "請求已被接受"
END_RE = re.compile(r"(任務已完成|等待回傳結果|等待用戶請求)[\s*`_>\"'「」。．.!！]*$")
FENCE_RE = re.compile(r"^```[^\n]*\n(.*?)^```[ \t]*$", re.S | re.M)   # 區塊結束的 ``` 必須獨占一行
FENCE_LINE_RE = re.compile(r"^\s*```[^`]*\s*$")
BLOCK_TAG_RE = re.compile(r"^\s*//\s*(API|RESPONSE)\s*$", re.I)
END_LINE_RE = re.compile(r"^\s*(任務已完成|等待回傳結果|等待用戶請求)[\s*`_>\"'「」。．.!！]*\s*$")
_ESC = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}
# 區塊寫法：@[ID]"內容"[ID]@，ID 由 AI 自行決定；區塊內容原樣保留，不需要任何跳脫
BLOCK_OPEN_RE = re.compile(r'@\[([A-Za-z0-9_-]{1,32})\]"')


def _match_block(s: str, i: int = 0):
    """若 s 在位置 i 開始一個 @[ID]" 區塊，回傳 (區塊結束位置, 內容, 是否已閉合)；否則回傳 None。
    結束標記必須與開頭的 ID 相同，因此內容中可以安全地出現引號、@" 與換行。"""
    m = BLOCK_OPEN_RE.match(s, i)
    if not m:
        return None
    close = '"[' + m.group(1) + ']@'
    j = s.find(close, m.end())
    if j == -1:
        return len(s), s[m.end():], False
    return j + len(close), s[m.end():j], True


def _block_text(body: str) -> str:
    """區塊內容的格式處理：開頭標記之後的第一個換行、結束標記之前的最後一個換行，不計入內容。"""
    if body.startswith("\r\n"):
        body = body[2:]
    elif body.startswith("\n"):
        body = body[1:]
    if body.endswith("\r\n"):
        body = body[:-2]
    elif body.endswith("\n"):
        body = body[:-1]
    return body


class ApiError(Exception):
    """API 執行失敗；訊息會原樣回傳給 AI。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _noop(_line: str) -> None:
    return None


def _ask_all(_name: str, _marked: bool) -> bool:
    """預設：每個 API 都要用戶確認（安全預設值）。主程式會換成依權限設定判斷的版本。"""
    return True


# 危險動作（刪除、PowerShell、程序、外部寄送 / 下載）：「危險動作詢問」模式下會要求用戶確認
DANGEROUS_APIS = frozenset({
    "basic.--", "basic.---",
    "basic.#+", "basic.#=", "basic.#-",
    "basic./+", "basic./-",
    "extra.xl.-",
    "extra.other.mail.send", "extra.other.web.dl",
})


def normalize_ai_output(raw: str) -> str:
    """修復 AI 漏掉 // API 或 // RESPONSE 區塊開啟標記的常見格式錯誤。

    正常格式不會被修改。若標題行出現在程式碼區塊外，補上獨立的
    ``` 開啟標記；若最後一個區塊未關閉，則在任務結束狀態前關閉。
    """
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    normalized: list[str] = []
    inside_fence = False
    fixed = False

    for line in lines:
        if FENCE_LINE_RE.match(line):
            normalized.append(line)
            inside_fence = not inside_fence
            continue

        tag_match = BLOCK_TAG_RE.match(line)
        if tag_match and not inside_fence:
            normalized.append("```")
            normalized.append(f"// {tag_match.group(1).upper()}")
            inside_fence = True
            fixed = True
            continue

        if inside_fence and END_LINE_RE.match(line):
            normalized.append("```")
            inside_fence = False
            fixed = True

        normalized.append(line)

    if inside_fence:
        # 結尾狀態可能和最後一個區塊之間缺少關閉標記。
        for idx in range(len(normalized) - 1, -1, -1):
            if END_LINE_RE.match(normalized[idx]):
                normalized.insert(idx, "```")
                fixed = True
                inside_fence = False
                break

    result = "\n".join(normalized).strip()
    if fixed:
        log.warning("已自動修正 AI 輸出格式：缺少程式碼區塊標記")
    return result


# ══════════════════════ 程序執行（plumbum） ══════════════════════
PIPE = -1      # 與 subprocess.PIPE 同值，供 plumbum popen 使用
STDOUT = -2    # 與 subprocess.STDOUT 同值


def capture_process(cmd, timeout: float | None = None, **popen_kwargs) -> tuple[int, Any, Any, bool]:
    """用 plumbum 啟動命令並等待結束，回傳 (returncode, stdout, stderr, 是否逾時)。"""
    proc = cmd.popen(**popen_kwargs)
    timed_out = threading.Event()
    timer = None
    if timeout is not None:
        def _kill() -> None:
            timed_out.set()
            try:
                proc.kill()
            except OSError:
                pass
        timer = threading.Timer(timeout, _kill)
        timer.daemon = True
        timer.start()
    try:
        out, err = proc.communicate()
    finally:
        if timer is not None:
            timer.cancel()
    return proc.returncode, out, err, timed_out.is_set()


# ══════════════════════ PowerShell ══════════════════════
def ps_wrap_command(cmd: str) -> str:
    """把使用者命令包成「只含 ASCII」的單行 PowerShell 敘述，避免中文在 stdin 管線中被錯誤解碼。

    做法：命令先以 UTF-8 轉為 Base64（純 ASCII），PowerShell 端再用 UTF-8 還原後執行。
    因此不論 PowerShell 讀取 stdin 時採用哪一種編碼（例如台灣的系統代碼頁 cp950），
    中文都不會損壞。還原後以 dot-source 執行，變數仍留在同一個工作階段中，跨回合可見。
    """
    payload = base64.b64encode(cmd.encode("utf-8")).decode("ascii")
    return (
        ". ([scriptblock]::Create([System.Text.Encoding]::UTF8.GetString("
        f"[System.Convert]::FromBase64String('{payload}'))))"
    )


class PsSession:
    """常駐的 PowerShell 程序（無視窗）。命令由 stdin 送入，輸出即時從 stdout 讀取。"""

    def __init__(self, cwd: Path):
        self.proc = local[PS_EXE][("-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-NoExit", "-Command", "-")].popen(
            cwd=str(cwd),
            stdin=PIPE,
            stdout=PIPE,
            stderr=STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=CREATE_NO_WINDOW,
        )
        self._queue: queue.Queue = queue.Queue()
        self._lock = threading.Lock()          # 同一環境的命令依序執行，避免輸出互相搶佔
        threading.Thread(target=self._pump, daemon=True).start()

        # 啟動後第一時間設定 UTF-8，並等初始化完成才允許外部送入其他命令。
        # 三個設定各自獨立 try，任何一個失敗都不影響其他設定，也不會漏掉下面的狀態輸出。
        # 指令本身只含 ASCII，因此即使 PowerShell 尚未切換輸入編碼也能正確讀取。
        startup_marker = f"__AGENT_UTF8_READY_{uuid.uuid4().hex}__"
        self.startup_lines: list[str] = []
        self._write(
            "try { $OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}; "
            "try { [Console]::InputEncoding = [System.Text.Encoding]::UTF8 } catch {}; "
            "try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}; "
            "Write-Output ('PowerShell encoding mode: input=' + [Console]::InputEncoding.WebName + ', output=' + [Console]::OutputEncoding.WebName); "
            f'Write-Output "{startup_marker}"'
        )
        deadline = time.monotonic() + PS_STARTUP_TIMEOUT
        while True:
            left = max(deadline - time.monotonic(), 0.01)
            try:
                line = self._queue.get(timeout=left)
            except queue.Empty as e:
                self.kill()
                raise ApiError(
                    f"PowerShell UTF-8 初始化逾時（超過 {PS_STARTUP_TIMEOUT} 秒）"
                ) from e
            if line is None:
                self.kill()
                raise ApiError("PowerShell 啟動失敗，無法完成 UTF-8 初始化")
            if line == startup_marker:
                break
            self.startup_lines.append(line)

    def _pump(self) -> None:
        try:
            for line in self.proc.stdout:
                self._queue.put(line.rstrip("\r\n"))
        finally:
            self._queue.put(None)

    def _write(self, text: str) -> None:
        self.proc.stdin.write(text + "\n")
        self.proc.stdin.flush()

    def alive(self) -> bool:
        return self.proc.poll() is None

    def run(self, cmd: str, on_line: Callable[[str], None]) -> list[str]:
        with self._lock:
            return self._run(cmd, on_line)

    def _run(self, cmd: str, on_line: Callable[[str], None]) -> list[str]:
        if not self.alive():
            raise ApiError("PowerShell 環境已結束，請重新建立")
        marker = f"__AGENT_END_{uuid.uuid4().hex}__"
        self._write(ps_wrap_command(cmd))
        self._write(f'Write-Output "{marker}"')
        lines: list[str] = []
        deadline = time.monotonic() + PS_TIMEOUT
        while True:
            left = max(deadline - time.monotonic(), 0.01)
            try:
                line = self._queue.get(timeout=left)
            except queue.Empty:
                self.kill()
                raise ApiError(f"執行逾時（超過 {PS_TIMEOUT} 秒），已銷毀該 PowerShell 環境")
            if line is None:
                raise ApiError("PowerShell 環境已意外結束")
            if line == marker:
                return lines
            lines.append(line)
            on_line(line)

    def kill(self) -> None:
        try:
            self.proc.kill()
        except OSError:
            pass


def _syntax_check(cmd: str) -> None:
    """用 test-powershell.ps1 檢查語法（不顯示視窗）；未通過就不執行。"""
    if not PS_TEST_SCRIPT.exists():
        raise ApiError("找不到 test-powershell.ps1，無法檢查語法")
    tmp_dir = Path(os.environ.get("TEMP") or tempfile.gettempdir())
    check_file = tmp_dir / f"agent_check_{uuid.uuid4().hex}.ps1"
    check_file.write_text(cmd, encoding="utf-8")
    try:
        # 語法檢查也是獨立的 PowerShell 程序，同樣在執行檢查腳本前切換為 UTF-8。
        def ps_quote(value: str | Path) -> str:
            return "'" + str(value).replace("'", "''") + "'"

        startup_command = (
            "$OutputEncoding = [System.Text.Encoding]::UTF8; "
            "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            f"& {ps_quote(PS_TEST_SCRIPT)} {ps_quote(check_file)}"
        )
        _, out, err, timed_out = capture_process(
            local[PS_EXE][("-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-Command", startup_command)],
            timeout=60,
            stdin=None,
            stdout=PIPE,
            stderr=PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        if timed_out:
            raise ApiError("PowerShell 語法檢查逾時")
        output = (out or "") + (err or "")
    finally:
        check_file.unlink(missing_ok=True)
    log.debug("語法檢查輸出: %s", output.strip()[:500])
    if "PASS!" not in output:
        raise ApiError("PowerShell 語法檢查未通過，命令未執行：\n" + output.strip()[:1500])


# ══════════════════════ 執行上下文與路徑 ══════════════════════
@dataclass
class Ctx:
    root: Path
    cwd: Path | None = None
    variables: dict[str, Any] = field(default_factory=dict)   # 跨回合保留
    sessions: dict[int, PsSession] = field(default_factory=dict)
    on_output: Callable[[str], None] = _noop                   # 即時輸出（PowerShell）
    needs_approval: Callable[[str, bool], bool] = _ask_all     # (API 名稱, 是否以 @ 標記) → 是否需要用戶確認
    read_log: dict[str, tuple[int, int]] = field(default_factory=dict)   # 已讀取的檔案 → (mtime_ns, size)

    def __post_init__(self) -> None:
        self.root = Path(self.root).resolve()
        self.cwd = Path(self.cwd).resolve() if self.cwd else self.root

    def close(self) -> None:
        for s in self.sessions.values():
            s.kill()
        self.sessions.clear()


def resolve_path(ctx: Ctx, raw: str) -> Path:
    """# = 工作根目錄；. = 目前路徑；.. = 上一層；也可直接寫絕對路徑。結果一定要在工作根目錄之內。"""
    s = str(raw).strip()
    if not s:
        raise ApiError("路徑不可為空")
    if re.match(r"^[A-Za-z]:", s) or s.startswith(("\\\\", "//")) or Path(s).is_absolute():
        target = Path(s)                              # 絕對路徑（磁碟或網路磁碟）
    else:
        s = s.replace("/", "\\")
        if s.startswith("#"):
            base, s = ctx.root, s[1:]
        else:
            base = ctx.cwd
        target = base
        for seg in s.split("\\"):
            if seg in ("", "."):
                continue
            target = target.parent if seg == ".." else target / seg
    target = target.resolve()
    if not target.is_relative_to(ctx.root):
        raise ApiError("路徑超出工作根目錄，已拒絕執行")
    return target


def rel_path(ctx: Ctx, p: Path) -> str:
    if p == ctx.root:
        return "#"
    return "#\\" + str(p.relative_to(ctx.root))


def _target(ctx: Ctx, path: str, kind: str = "any") -> Path:
    p = resolve_path(ctx, path)
    ok = {"any": p.exists(), "file": p.is_file(), "dir": p.is_dir()}[kind]
    if not ok:
        label = {"any": "路徑", "file": "檔案", "dir": "資料夾"}[kind]
        raise ApiError(f"找不到{label}: {path}")
    return p


def _guard(ctx: Ctx, p: Path) -> None:
    if p == ctx.root:
        raise ApiError("不可對工作根目錄本身執行此操作")


def check_name(name: str) -> None:
    if not name or name in (".", "..") or BAD_NAME_RE.search(name):
        raise ApiError(f"名稱不合法: {name!r}")


def _child(d: Path, name: str) -> Path:
    check_name(name)
    return d / name


def _new(p: Path) -> None:
    if p.exists():
        raise ApiError(f"已存在同名的檔案或資料夾: {p.name}")


def _carry_read(ctx: Ctx, old: Path, new: Path, *, is_dir: bool, keep: bool) -> None:
    """改名、移動、複製後，把讀取紀錄搬到（或複製到）新路徑，讓 AI 不必重新讀取就能修改。
    搬移與改名會保留 mtime 與大小，複製（copy2）也會保留，因此紀錄仍然有效。"""
    o, n = str(old), str(new)
    for k in list(ctx.read_log):
        if k == o or (is_dir and k.startswith(o + os.sep)):
            rec = ctx.read_log[k] if keep else ctx.read_log.pop(k)
            ctx.read_log[n + k[len(o):]] = rec


def _no_nest(src: Path, dest_dir: Path) -> None:
    if dest_dir == src or src in dest_dir.parents:
        raise ApiError("不可複製或移動到自己的子資料夾內")


def _children(d: Path, files: bool) -> list[Path]:
    items = [x for x in d.iterdir() if (x.is_file() if files else x.is_dir())]
    return sorted(items, key=lambda x: x.name.lower())


def _page(items: list, low: int, high: int) -> tuple[int, int, list]:
    """回傳 (實際起點, 實際終點, 範圍內的項目)。high 寫 -1 表示到最後一個。"""
    if low < 1:
        raise ApiError("範圍不正確（low 需 ≥ 1）")
    if high == -1:
        if not items:
            return low, 0, []                   # 空資料夾：列出結果為空，不是錯誤
        high = len(items)
    if high < low:
        raise ApiError("範圍不正確（high 需 ≥ low，high 可寫 -1 表示全部）")
    high = min(high, len(items))
    return low, high, items[low - 1:high]


# ══════════════════════ 文字 / 搜尋工具 ══════════════════════
# ══════════════════════ 文字讀寫（編碼 / 換行 / 讀取守門）══════════════════════
TEXT_ENCODINGS = ("utf-8", "cp950", "gbk")          # 依序嘗試；UTF-8 含 BOM 另行處理
PREFIX_RE = re.compile(r"^\d+ \| ?")                 # 讀取輸出的行號前綴 "N | "
PREVIEW_CONTEXT = 3                                  # 修改後預覽：修改處前後各幾行
PREVIEW_MAX_ROWS = 60


@dataclass
class Doc:
    text: str      # 內容，換行統一為 \n（比對與編輯都在這個格式上進行）
    enc: str       # 原檔編碼，寫回時使用
    eol: str       # 原檔換行 "\r\n" 或 "\n"，寫回時還原


def _norm(s: str) -> str:
    return s.replace("\r\n", "\n")


def _load(p: Path) -> Doc:
    data = p.read_bytes()
    if b"\x00" in data:
        raise ApiError("此檔案是二進位檔，無法讀取或編輯")
    if data.startswith(codecs.BOM_UTF8):
        enc, raw = "utf-8-sig", data.decode("utf-8-sig")
    else:
        for enc in TEXT_ENCODINGS:
            try:
                raw = data.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ApiError("無法判斷此檔案的編碼（支援 UTF-8、Big5、GBK），無法讀取或編輯")
    eol = "\r\n" if "\r\n" in raw else "\n"
    return Doc(text=_norm(raw), enc=enc, eol=eol)


def _read_text(p: Path) -> str:
    return _load(p).text


def _commit(ctx: Ctx, p: Path, doc: Doc) -> None:
    """寫回檔案：還原原檔的換行與編碼；先寫暫存檔再取代，中途失敗不會損毀原檔。"""
    out = doc.text.replace("\n", doc.eol) if doc.eol == "\r\n" else doc.text
    try:
        data = out.encode(doc.enc)
    except UnicodeEncodeError as e:
        raise ApiError(f"內容含有 {doc.enc} 無法表示的字元，請改用 UTF-8 或移除該字元") from e
    tmp = p.with_name(f"{p.name}.tmp-{secrets.token_hex(4)}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, p)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise ApiError(f"寫入失敗: {e}") from e
    if str(p) in ctx.read_log:                      # 自己寫入後，記錄更新為新的狀態
        _mark_read(ctx, p)


def _mark_read(ctx: Ctx, p: Path) -> None:
    st = p.stat()
    ctx.read_log[str(p)] = (st.st_mtime_ns, st.st_size)


def _check_fresh(ctx: Ctx, p: Path) -> None:
    """修改前的守門：必須先讀過，且讀取之後檔案沒有被改過。"""
    rec = ctx.read_log.get(str(p))
    if rec is None:
        raise ApiError("尚未讀取此檔案，請先用 API.basic.! 讀取內容，再進行修改")
    st = p.stat()
    if (st.st_mtime_ns, st.st_size) != rec:
        raise ApiError("檔案在讀取後已被修改，請重新用 API.basic.! 讀取後再修改")


def _syntax_warning(p: Path, text: str) -> str | None:
    """.py 與 .json 的語法檢查；只回報，不阻止寫入（多步驟修改的中間狀態可能暫時不完整）。"""
    suffix = p.suffix.lower()
    try:
        if suffix == ".py":
            compile(text, str(p), "exec")
        elif suffix == ".json":
            json.loads(text)
    except SyntaxError as e:
        return f"語法錯誤：第 {e.lineno} 行 {e.msg}"
    except ValueError as e:                         # json.JSONDecodeError 屬於 ValueError
        return f"JSON 格式錯誤：{e}"
    return None


def _preview(text: str, st: int, new_len: int) -> tuple[int, int, str]:
    """修改後的預覽：回傳 (起始行, 結束行, 修改處前後幾行的內容)。"""
    lines = LINE_RE.findall(text) or [""]
    starts: list[int] = []
    pos = 0
    for ln in lines:
        starts.append(pos)
        pos += len(ln)
    first = bisect.bisect_right(starts, st)
    last = bisect.bisect_right(starts, st + max(new_len - 1, 0))
    lo = max(1, first - PREVIEW_CONTEXT)
    hi = min(len(lines), last + PREVIEW_CONTEXT)
    rows = [f"{n} | {lines[n - 1].rstrip(chr(13) + chr(10))}" for n in range(lo, hi + 1)]
    if len(rows) > PREVIEW_MAX_ROWS:
        rows = rows[:PREVIEW_MAX_ROWS] + ["…(預覽已截斷)"]
    return first, last, "\n".join(rows)


def _is_numbered(s: str) -> bool:
    return all(PREFIX_RE.match(ln) for ln in s.split("\n"))


def _strip_numbers(s: str) -> str:
    return "\n".join(PREFIX_RE.sub("", ln, count=1) for ln in s.split("\n"))


def _lines(s: str) -> list[str]:
    return LINE_RE.findall(s) or [""]


def _compile(pattern: str) -> re.Pattern:
    try:
        return re.compile(pattern)
    except re.error as e:
        raise ApiError(f"正則表達式錯誤：{e}") from e


@dataclass(frozen=True)
class Pat:
    """搜尋條件：src 為給用戶/AI 看的原文（一般文字或 re"..."），rx 為實際比對用的正則。
    regex 為 True 表示使用者以 re"..." 指定正則；一般文字搜尋沒有結果時才會改用 KMP 回退。"""
    src: str
    rx: re.Pattern
    regex: bool = False


def _literal_pat(text: str) -> Pat:
    if text == "":
        raise ApiError("搜尋文字不可為空")
    return Pat(src=text, rx=re.compile(re.escape(text)))


def _regex_pat(body: str) -> Pat:
    if body == "":
        raise ApiError("搜尋的正則不可為空")
    return Pat(src=f're"{body}"', rx=_compile(body), regex=True)


def read_pat(raw: str, ctx: Ctx) -> Pat:
    """pat 寫法：\"文字\" 或 一般文字 → 原文比對；re\"正則\" → 正則表達式（反斜線原樣保留）。"""
    s = str(raw).strip()
    mb = _match_block(s)
    if mb:
        end, body, closed = mb
        if not closed or end != len(s):
            raise ApiError('區塊未正確結束：請用與開頭相同的 ID 結束，例如 @[t1]"…"[t1]@')
        return _literal_pat(_block_text(body))
    if len(s) >= 6 and s.startswith('re@"') and s.endswith('"@'):
        return _regex_pat(s[4:-2])
    if len(s) >= 4 and s.startswith('re"') and s.endswith('"'):
        return _regex_pat(s[3:-1].replace('\\"', '"'))
    if len(s) >= 4 and s.startswith('@"') and s.endswith('"@'):
        return _literal_pat(s[2:-2])
    if len(s) >= 2 and s[0] == s[-1] == '"':
        return _literal_pat(_unescape(s[1:-1]))
    m = VAR_RE.match(s)
    if m and m.group(1) in ctx.variables:
        return _literal_pat(str(resolve_var(ctx, s)))
    return _literal_pat(s)


def size_text(n: int) -> str:
    """檔案大小顯示：小於 1KB 用 b，小於 1MB 用 kb，其餘用 mb（一位小數）。"""
    if n < 1024:
        return f"{n}b"
    kb = n / 1024
    if kb < 1024:
        return f"{kb:.1f}kb"
    return f"{kb / 1024:.1f}mb"


def file_meta(p: Path, body: str | None = None) -> dict:
    """檔案資訊：總行數 line、總字元數 char、大小 size。二進位檔無法計算行數與字元數時為 null。"""
    meta: dict = {}
    try:
        text = _read_text(p) if body is None else body
        meta["line"] = len(LINE_RE.findall(text))
        meta["char"] = len(text)
    except (ApiError, OSError):
        meta["line"] = None
        meta["char"] = None
    try:
        meta["size"] = size_text(p.stat().st_size)
    except OSError:
        meta["size"] = None
    return meta


def folder_meta(d: Path) -> dict:
    """資料夾資訊：第一層的檔案數 file、第一層的資料夾數 folder（不含更深層）。"""
    files = folders = 0
    try:
        for c in d.iterdir():
            if c.is_dir():
                folders += 1
            else:
                files += 1
    except OSError:
        return {"file": None, "folder": None}
    return {"file": files, "folder": folders}


def entry_meta(p: Path) -> dict:
    """檔案或資料夾的資訊（依實際類型決定欄位）。"""
    return folder_meta(p) if p.is_dir() else file_meta(p)


def _find(text: str, rx: re.Pattern, pattern: str) -> list[dict]:
    out = []
    for m in rx.finditer(text):
        if m.end() == m.start():
            continue
        l1 = text.count("\n", 0, m.start()) + 1
        l2 = text.count("\n", 0, m.end() - 1) + 1
        out.append({"match": f"{l1}~{l2}", "text": m.group(0), "re": pattern})
    return out


class RawText(str):
    """原樣輸出的文字（不做 JSON 跳脫），供讀取檔案時回傳給 AI。"""


def dump(value: Any) -> str:
    if isinstance(value, RawText):              # 原樣輸出；讀取的分段由 API 自行控制，不在這裡切斷
        return str(value)
    try:
        s = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        s = str(value)
    return s if len(s) <= MAX_OUTPUT_CHARS else s[:MAX_OUTPUT_CHARS] + "…(內容過長 已截斷)"


def _clip(s: str) -> str:
    return s if len(s) <= MAX_OUTPUT_CHARS else s[:MAX_OUTPUT_CHARS] + "…(內容過長 已截斷)"


# ══════════════════════ API 註冊 ══════════════════════
@dataclass(frozen=True)
class ApiSpec:
    name: str
    params: dict[str, str]          # 參數名 → 型別（順序 = 位置參數順序）
    optional: frozenset
    fn: Callable[..., Any]
    title: str = ""                 # 給用戶看的說明（見 TITLES）


API_REGISTRY: dict[str, ApiSpec] = {}           # 名稱 → 第一個註冊的寫法（向後相容）
API_OVERLOADS: dict[str, list[ApiSpec]] = {}   # 名稱 → 所有寫法（依註冊順序）

# 給用戶看的說明（模板中的 {參數名} 會被實際參數取代）。新增 API 時在這裡加一行即可。
TITLES: dict[str, str] = {
    "basic.+": "在 {path} 最後面加入文字",
    "basic.=": "替換 {path} 中的 {changed} 行代碼",
    "basic.=*": "一次替換 {path} 中的多處文字",
    "basic.++": "建立檔案 {name}（位於 {dir}）",
    "basic.--": "刪除檔案 {path}",
    "basic.==": "將檔案 {path} 重新命名為 {new}",
    "basic.+++": "建立資料夾 {name}（位於 {dir}）",
    "basic.---": "刪除資料夾 {path}",
    "basic.===": "將資料夾 {path} 重新命名為 {new}",
    "basic.%": "複製檔案 {path} 到 {dir}",
    "basic.%%": "複製資料夾 {path} 到 {dir}",
    "basic.~": "移動檔案 {path} 到 {dir}",
    "basic.~~": "移動資料夾 {path} 到 {dir}",
    "basic.?": "在 {path} 中搜尋：{text}",
    "basic.??": "在 {dir} 的所有檔案中搜尋：{text}",
    "basic.???": "在 {dir} 中搜尋檔案或資料夾名稱：{text}",
    "basic.!": "讀取 {path} 第 {line1} 行至{line2_text}",
    "basic.!!": "列出 {dir} 中的檔案",
    "basic.!!!": "列出 {dir} 中的資料夾",
    "basic.#+": "建立 PowerShell 環境（編號 {id}）",
    "basic.#=": "執行 PowerShell 指令（環境 {id}）",
    "basic.#-": "關閉 PowerShell 環境（編號 {id}）",
    "basic./+": "啟動程式 {process}",
    "basic./-": "結束程式 {process}",
    "extra.xl.=": "在 Excel 活頁簿 {path} 的分頁 {sheet} 的 {pos} 寫入資料",
    "extra.xl.+": "在 Excel 活頁簿 {path} 新增分頁 {name}",
    "extra.xl.-": "在 Excel 活頁簿 {path} 刪除分頁 {name}",
    "extra.xl.==": "將 Excel 活頁簿 {path} 的分頁 {name} 重新命名為 {new}",
    "extra.xl.!": "讀取 Excel 活頁簿 {path} 的分頁 {name} 範圍資料",
    "extra.xl.?": "在 Excel 活頁簿 {path} 的分頁 {name} 中搜尋：{re}",
    "extra.xl.??": "在 Excel 活頁簿 {path} 的所有分頁中搜尋：{re}",
    "extra.zip+": "壓縮 {path}（加密）",
    "extra.zip-": "解壓縮 {path}",
    "extra.other.web.dl": "下載 {url} 到 {path}",
    "extra.other.mail.send": "寄送郵件給 {mail}",
    "extra.other.attr.=": "修改 {path} 的檔案屬性",
    "extra.other.attr.!": "讀取 {path} 的檔案屬性",
    "extra.other.attr.!!": "讀取 {dir} 中檔案的屬性",
    "extra.other.attr.!!!": "讀取 {dir} 中資料夾的屬性",
}


class _SafeDict(dict):
    def __missing__(self, key):
        return "?"


def _friendly(value):
    """用戶看得懂的路徑：# 顯示為「工作資料夾」，反斜線改成 /；搜尋條件顯示原文。"""
    if isinstance(value, Pat):
        return value.src
    if isinstance(value, str) and value.startswith("#"):
        return "工作資料夾" + re.sub(r"[\\/]+", "/", value[1:])
    return value


def _range_texts(args: dict) -> dict:
    """範圍結尾 -1 顯示為「最後一行／最後一個」，其餘顯示為「第 N 行／個」。"""
    out = {}
    if "line2" in args:
        out["line2_text"] = "最後一行" if args["line2"] == -1 else f"第 {args['line2']} 行"
    if "high" in args:
        out["high_text"] = "最後一個" if args["high"] == -1 else f"第 {args['high']} 個"
    return out


def changed_line_count(old: str, new: str) -> int:
    """實際變動的行數：去掉兩段文字開頭與結尾相同的行，取剩下的中間部分較多的一邊。"""
    a, b = old.split("\n"), new.split("\n")
    head = 0
    while head < min(len(a), len(b)) and a[head] == b[head]:
        head += 1
    tail = 0
    while tail < min(len(a), len(b)) - head and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    return max(len(a) - head - tail, len(b) - head - tail)


def human_title(name: str, args: dict, template: str | None = None) -> str:
    """把 API 呼叫轉成用戶看得懂的一句話。template 為該寫法專用的說明（同名多寫法時使用）。"""
    if name == "basic./+" and URL_RE.match(str(args.get("process", "")).strip()):
        return f"在瀏覽器開啟 {str(args['process']).strip()}"
    tpl = template or TITLES.get(name) or "執行操作"
    try:
        shown = {k: _friendly(v) for k, v in args.items()}
        shown.update(_range_texts(args))
        if name == "basic.=" and "old" in args and "new" in args:
            shown["changed"] = changed_line_count(args["old"], args["new"])
        return tpl.format_map(_SafeDict(shown))
    except (ValueError, IndexError):
        return tpl


def api(name: str, params: dict[str, str], optional: tuple[str, ...] = (), title: str | None = None):
    def deco(fn: Callable[..., Any]):
        spec = ApiSpec(name, dict(params), frozenset(optional), fn, title or TITLES.get(name, ""))
        API_OVERLOADS.setdefault(name, []).append(spec)
        API_REGISTRY.setdefault(name, spec)
        return fn
    return deco


# ══════════════════════ 參數解析 ══════════════════════
def split_args(s: str) -> list[str]:
    """依頂層逗號切開參數；保留引號、@"..."@、[...] 與 (...) 的完整內容。"""
    out: list[str] = []
    buf: list[str] = []
    depth, i, n = 0, 0, len(s)
    while i < n:
        mb = _match_block(s, i)
        if mb:
            buf.append(s[i:mb[0]])
            i = mb[0]
            continue
        if s.startswith('@"', i):
            end = s.find('"@', i + 2)
            end = n if end == -1 else end + 2
            buf.append(s[i:end])
            i = end
            continue
        c = s[i]
        last = "".join(buf).rstrip()[-1:]     # 單引號只在參數開頭或 = ( [ 之後視為字串
        if c == '"' or (c == "'" and last in ("", "=", "(", "[")):
            j = i + 1
            while j < n and s[j] != c:
                j += 2 if (c == '"' and s[j] == "\\") else 1
            buf.append(s[i:j + 1])
            i = j + 1
            continue
        if c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        if c == "," and depth == 0:
            out.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return [x for x in out if x]


def _unescape(s: str) -> str:
    out, i = [], 0
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s) and s[i + 1] in _ESC:
            out.append(_ESC[s[i + 1]])
            i += 2
        else:
            out.append(s[i])
            i += 1
    return "".join(out)


def resolve_var(ctx: Ctx, expr: str) -> Any:
    m = VAR_RE.match(expr.strip())
    if not m or m.group(1) not in ctx.variables:
        raise ApiError(f"未定義的變數: {expr.strip()}（請先用 DEFINE 定義）")
    val = ctx.variables[m.group(1)]
    for key, idx in TOKEN_RE.findall(m.group(2)):
        try:
            if idx:
                val = val[int(idx)]
            elif isinstance(val, list) and key.isdigit():
                val = val[int(key)]
            else:
                val = val[key]
        except (KeyError, IndexError, TypeError) as e:
            raise ApiError(f"變數路徑取值失敗: {expr.strip()}") from e
    return val


def read_value(raw: str, ctx: Ctx, ptype: str = "any") -> Any:
    if ptype == "pat":
        return read_pat(raw, ctx)
    s = raw.strip()
    mb = _match_block(s)
    if mb:
        end, body, closed = mb
        if not closed or end != len(s):
            raise ApiError('區塊未正確結束：請用與開頭相同的 ID 結束，例如 @[t1]"…"[t1]@')
        return _block_text(body)
    if len(s) >= 4 and s.startswith('@"') and s.endswith('"@'):
        body = s[2:-2]                       # 多行原樣保留
        if body.startswith("\r\n"):
            return body[2:]
        if body.startswith("\n"):
            return body[1:]
        return body
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        body = s[1:-1]
        if s[0] == '"':
            return _unescape(body) if ptype in ("text", "any") else body.replace('\\"', '"')
        return body                          # 單引號 = 原樣字串（同 PowerShell）
    if s.startswith("[") and s.endswith("]"):
        inner = ptype[5:] if ptype.startswith("list:") else "any"
        return [read_value(x, ctx, inner) for x in split_args(s[1:-1])]
    low = s.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "none"):
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    m = VAR_RE.match(s)
    if m and m.group(1) in ctx.variables:
        return resolve_var(ctx, s)
    return s


def coerce(value: Any, ptype: str) -> Any:
    if ptype.startswith("list:"):
        if not isinstance(value, list):
            raise ApiError("參數必須為陣列，例如 [\"#\\a\", \"#\\b\"]")
        return [coerce(v, ptype[5:]) for v in value]
    if ptype in RAW_STR_TYPES:
        return str(value)
    if ptype == "int":
        try:
            return int(value)
        except (TypeError, ValueError) as e:
            raise ApiError(f"參數必須為整數: {value!r}") from e
    if ptype == "int*":
        return "*" if value == "*" else coerce(value, "int")
    if ptype == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        raise ApiError(f"參數必須為 true 或 false: {value!r}")
    return value


RAW_STR_TYPES = ("path", "raw", "text")


def bind_args(spec: ApiSpec, argstr: str, ctx: Ctx) -> dict[str, Any]:
    """支援位置參數 (a, b) 與具名參數 (arg1=a, arg2=b)。"""
    values: dict[str, Any] = {}
    names = list(spec.params)
    for piece in split_args(argstr):
        m = KW_RE.match(piece)
        if m:
            key, raw = m.group(1), m.group(2)
            if key not in spec.params:
                raise ApiError(f"未知參數: {key}（API.{spec.name} 可用參數: {', '.join(names)}）")
        else:
            free = [n for n in names if n not in values]
            if not free:
                raise ApiError(f"參數數量超過 API.{spec.name} 的定義")
            key, raw = free[0], piece
        if key in values:
            raise ApiError(f"參數重複: {key}")
        value = read_value(raw, ctx, spec.params[key])
        if value is None:
            if key in spec.optional:
                continue
            raise ApiError(f"參數 {key} 不可為 null")
        values[key] = coerce(value, spec.params[key])
    missing = [n for n in names if n not in values and n not in spec.optional]
    if missing:
        raise ApiError("缺少必填參數: " + ", ".join(missing))
    return values


def _signature(spec: ApiSpec) -> str:
    return ", ".join(f"{k}:{v}" for k, v in spec.params.items())


def bind_overloads(name: str, argstr: str, ctx: Ctx) -> tuple[ApiSpec, dict[str, Any]]:
    """依參數挑出符合的寫法；都不符合時，列出每種寫法的錯誤讓 AI 修正。"""
    specs = API_OVERLOADS.get(name)
    if not specs:
        raise ApiError(f"目前尚未支援 API.{name}")
    failures: list[tuple[ApiSpec, str]] = []
    for spec in specs:
        try:
            return spec, bind_args(spec, argstr, ctx)
        except ApiError as e:
            failures.append((spec, e.message))
        except Exception as e:  # noqa: BLE001
            failures.append((spec, f"參數解析失敗: {e!r}"))
    if len(failures) == 1:
        raise ApiError(failures[0][1])
    hints = "；".join(f"API.{s.name}({_signature(s)})：{msg}" for s, msg in failures)
    raise ApiError(f"參數不符合 API.{name} 的任何寫法 → {hints}")


# ══════════════════════ AI 輸出解析 ══════════════════════
@dataclass
class ParsedOutput:
    items: list[tuple[str, str]]     # (response|api, 內容)，順序與 AI 輸出一致
    end: str                         # 任務已完成 / 等待回傳結果 / 等待用戶請求


def response_text(s: str) -> str:
    """RESPONSE 區塊內的反引號轉義：兩個反引號 `` 還原為一個 `。
    例如要顯示 ``` 就寫成六個反引號。"""
    return s.replace("``", "`")


def parse_ai_output(raw: str) -> ParsedOutput | None:
    """解析格式化輸出；會先嘗試修復缺少程式碼區塊標記的常見錯誤。"""
    text = normalize_ai_output(raw).replace("\r\n", "\n").strip()
    if not text.startswith(HEADER):
        return None
    m = END_RE.search(text)
    if not m:
        return None
    body = text[len(HEADER):m.start()]
    items: list[tuple[str, str]] = []
    matches = list(FENCE_RE.finditer(body))
    # 每個區塊應有一組開啟與關閉的 ```；多出來的獨立 ``` 代表 RESPONSE 內有未轉義的反引號，
    # 直接視為格式錯誤讓 AI 重試，避免內容被悄悄截斷。（``` 後面還接著反引號的不算，例如 ``````python）
    stray = sum(1 for ln in body.split("\n") if re.match(r"^\s*```(?!`)", ln))
    if stray != 2 * len(matches):
        return None
    for fm in matches:
        content = fm.group(1).strip("\n")
        tag, _, rest = content.partition("\n")
        tag = tag.strip().upper()
        if tag == "// RESPONSE":
            items.append(("response", response_text(rest.strip("\n"))))
        elif tag == "// API":
            items.append(("api", rest))
        else:
            return None
    if not items:
        return None
    return ParsedOutput(items, m.group(1))


def split_statements(body: str) -> list[str]:
    """依換行或頂層分號切成語句；忽略 // 註解。"""
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        s = "".join(buf).strip()
        if s:
            out.append(s)
        buf.clear()

    depth, i, n = 0, 0, len(body)
    while i < n:
        mb = _match_block(body, i)
        if mb:
            buf.append(body[i:mb[0]])
            i = mb[0]
            continue
        if body.startswith('@"', i):
            end = body.find('"@', i + 2)
            end = n if end == -1 else end + 2
            buf.append(body[i:end])
            i = end
            continue
        c = body[i]
        if c == '"':
            j = i + 1
            while j < n and body[j] != '"':
                j += 2 if body[j] == "\\" else 1
            buf.append(body[i:j + 1])
            i = j + 1
            continue
        if body.startswith("//", i):
            j = body.find("\n", i)
            i = n if j == -1 else j
            continue
        if c in "([":
            depth += 1
        elif c in ")]":
            depth = max(0, depth - 1)
        if depth == 0 and c in ";\n":
            flush()
            i += 1
            continue
        buf.append(c)
        i += 1
    flush()
    return out


# 讀取類 API：目的就是取得資訊，結果必須用 DEFINE 接住並 RETURN，否則 AI 看不到結果
READ_APIS = frozenset({
    "basic.!", "basic.!!", "basic.!!!",
    "basic.?", "basic.??", "basic.???",
    "basic.#?", "basic.#!",
    "extra.xl.!", "extra.xl.?", "extra.xl.??",
    "extra.other.attr.!", "extra.other.attr.!!", "extra.other.attr.!!!",
})


def find_unreturned_reads(body: str) -> list[str]:
    """回傳沒有用 DEFINE 接住回傳值的讀取類 API 語句（它們的結果會被丟掉）。"""
    out: list[str] = []
    for stmt in split_statements(body):
        m = CALL_RE.match(stmt)
        if m and m.group(1) is None and m.group(3) in READ_APIS:
            out.append(stmt)
    return out


# ══════════════════════ 執行器 ══════════════════════
@dataclass
class BlockResult:
    returns: list[tuple[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    denied: list[str] = field(default_factory=list)     # 被用戶拒絕的請求（含中文說明）
    skipped: list[str] = field(default_factory=list)    # 因前面被拒絕而未執行的語句


Emit = Callable[..., dict]
Approve = Callable[[dict], Awaitable[bool]]


def _mark(step: dict, status: str, detail: str = "") -> None:
    step["status"] = status
    step["detail"] = detail


def explain_exception(e: Exception) -> str:
    """把常見的未預期例外轉成 AI 看得懂、能自行修正的說明；其他情況保留原始錯誤。"""
    if isinstance(e, PermissionError):
        return ("權限不足或檔案被占用（可能是唯讀、正被其他程式開啟，或是資料夾不可寫）。"
                "請先用 API.extra.other.attr.! 查看屬性，必要時用 API.extra.other.attr.= 取消唯讀後再試；"
                "若檔案正被開啟，請用戶關閉該程式。")
    if isinstance(e, FileNotFoundError):
        return ("找不到檔案或資料夾。請先用 API.basic.!! 或 API.basic.!!! 確認實際路徑與名稱，再重新執行。")
    if isinstance(e, FileExistsError):
        return "目標已存在。請先用 API.basic.!! 或 API.basic.!!! 確認現有內容，或改用其他名稱。"
    if isinstance(e, IsADirectoryError):
        return "目標是資料夾，不是檔案。請改用資料夾相關的 API（例如 API.basic.+++、API.basic.---）。"
    if isinstance(e, NotADirectoryError):
        return "路徑中有一段不是資料夾。請先用 API.basic.!!! 確認上層路徑。"
    return f"內部錯誤: {e!r}"


async def run_spec(ctx: Ctx, spec: ApiSpec, args: dict[str, Any]) -> Any:
    try:
        res = await asyncio.to_thread(spec.fn, ctx, **args)
    except ApiError as e:
        return {"status": "ERROR", "message": e.message}
    except Exception as e:  # noqa: BLE001 — 任何未預期錯誤都回報給 AI，不讓程式崩潰
        log.exception("API.%s 內部錯誤", spec.name)
        return {"status": "ERROR", "message": explain_exception(e)}
    return {"status": "OK", "message": "OK"} if res is None else res


async def _run_call(ctx: Ctx, m: re.Match, emit: Emit, approve: Approve, res: BlockResult) -> bool:
    """執行一個 API 呼叫。回傳 False 代表失敗或被拒絕，呼叫端應中止本區塊。"""
    at = m.group(2)                               # 是否為 @[API...] 標記（需用戶確認）
    var, name, argstr = m.group(1), m.group(3), m.group(4)
    label = (f"@[API.{name}({argstr.strip()})]" if at else f"API.{name}({argstr.strip()})")
    step = emit("api", "執行操作", "running")
    step["raw"] = label
    try:
        spec, args = bind_overloads(name, argstr, ctx)
    except ApiError as e:
        _fail(step, res, var, ctx, f"API.{name}", e.message)
        return False
    except Exception as e:  # noqa: BLE001
        _fail(step, res, var, ctx, f"API.{name}", f"參數解析失敗: {e!r}")
        return False
    step["text"] = human_title(name, args, spec.title)
    log.debug("API.%s 參數: %s", name, dump(args))

    if ctx.needs_approval(name, bool(at)):       # 依權限設定決定是否需要用戶確認
        step["status"] = "pending"
        if not await approve(step):
            _mark(step, "denied", "用戶拒絕執行")
            res.denied.append(f"{step['text']}（{label}）")
            return False

    step["status"] = "running"
    ctx.on_output = lambda line, s=step: (s["output"].append(line), log.debug("PS> %s", line))
    try:
        result = await run_spec(ctx, spec, args)
    finally:
        ctx.on_output = _noop
    log.debug("API.%s 結果: %s", name, dump(result))
    failed = isinstance(result, dict) and result.get("status") == "ERROR"
    step["status"] = "error" if failed else "ok"
    step["detail"] = dump(result)
    if failed:
        res.errors.append(f"API.{name} 失敗：{result.get('message', '未知錯誤')}")
    if var:
        ctx.variables[var] = result
    return not failed


def _fail(step: dict, res: BlockResult, var: str | None, ctx: Ctx, where: str, message: str) -> None:
    _mark(step, "error", message)
    res.errors.append(f"{where} 失敗：{message}")
    if var:
        ctx.variables[var] = {"status": "ERROR", "message": message}


async def _run_statement(ctx: Ctx, stmt: str, emit: Emit, approve: Approve, res: BlockResult) -> bool:
    """執行單一語句。回傳 False 代表此語句失敗或被拒絕，本區塊應中止。"""
    m = RETURN_RE.match(stmt)
    if m:
        name = m.group(1).strip()
        step = emit("return", f"回傳變數 {name}")
        if name.startswith("API."):
            msg = "RETURN 只能回傳變數，請先用 DEFINE 接住 API 的回傳值"
            _mark(step, "error", msg)
            res.errors.append(msg)
            return False
        try:
            val = resolve_var(ctx, name)
        except ApiError as e:
            _mark(step, "error", e.message)
            res.errors.append(f"RETURN {name}：{e.message}")
            return False
        res.returns.append((name, val))
        step["detail"] = dump(val)
        return True

    m = CALL_RE.match(stmt)
    if m:
        return await _run_call(ctx, m, emit, approve, res)

    if BAD_MARK_RE.match(stmt):
        msg = "標記寫法錯誤：危險操作請寫成 @[API.xxx(...)]，不可寫成 @API.xxx"
        step = emit("error", "標記寫法錯誤", "error", msg)
        step["raw"] = stmt
        res.errors.append(msg)
        return False

    m = DEFINE_RE.match(stmt)
    if m:
        name, expr = m.group(1), m.group(2)
        step = emit("define", f"設定變數 {name}")
        try:
            ctx.variables[name] = read_value(expr, ctx, "any")
            step["detail"] = dump(ctx.variables[name])
        except ApiError as e:
            _mark(step, "error", e.message)
            res.errors.append(f"DEFINE {name}：{e.message}")
            return False
        return True

    log.warning("無法解析的語句: %s", stmt[:300])
    step = emit("error", "無法解析的語句", "error",
                "語句格式不正確：字串未正確閉合，或字串內含換行（多行文字請用 @[ID]\"…\"[ID]@ 區塊，或 \\n）")
    step["raw"] = stmt                       # 原始語句：展開後才看得到
    res.errors.append(f"無法解析的語句：{stmt[:120]}")
    return False


async def run_block(ctx: Ctx, body: str, emit: Emit, approve: Approve) -> BlockResult:
    """依序執行 // API 區塊內的語句。任一語句失敗（錯誤或用戶拒絕）即中止本區塊，
    其後的語句全部記入 skipped，讓 AI 知道哪些沒有執行。"""
    res = BlockResult()
    stmts = split_statements(body)
    for idx, stmt in enumerate(stmts):
        if not await _run_statement(ctx, stmt, emit, approve, res):
            res.skipped += stmts[idx + 1:]
            break
    return res


# ══════════════════════════════════════════════════════════════════════
#                              API 實作
#   每個函式的第一個參數固定是 ctx；其餘參數名稱就是 AI 呼叫時的參數名稱。
# ══════════════════════════════════════════════════════════════════════

# ── basic：文字編輯 ──────────────────────────────────────────────────
@api("basic.+", {"path": "path", "text": "text"})
def basic_append(ctx, path, text):
    """在檔案最後面插入 text。若檔案末尾沒有換行，會自動補上換行（避免接在最後一行後面）；
    要空一行請在 text 開頭加 \\n。"""
    p = _target(ctx, path, "file")
    doc = _load(p)
    new = _norm(text)
    if doc.text and not doc.text.endswith("\n") and not new.startswith("\n"):
        doc.text += "\n"
    doc.text += new
    _commit(ctx, p, doc)


MAX_CANDIDATES = 8          # 多處匹配時最多列出幾處
CONTEXT_LINES = 3           # 每處匹配前後各列出幾行周圍程式碼


def _find_all(s: str, sub: str) -> list[int]:
    """回傳 sub 在 s 中所有不重疊出現的起始位置。"""
    out: list[int] = []
    i = s.find(sub)
    while i != -1:
        out.append(i)
        i = s.find(sub, i + len(sub))
    return out


def _ambiguous_message(s: str, old: str, starts: list[int]) -> str:
    """多處匹配時的錯誤訊息：列出每處匹配及周圍程式碼，讓 AI 自行決定要怎麼補充 old。"""
    lines = LINE_RE.findall(s) or [""]
    line_starts: list[int] = []
    pos = 0
    for ln in lines:
        line_starts.append(pos)
        pos += len(ln)

    def line_of(offset: int) -> int:          # 1-based 行號
        return bisect.bisect_right(line_starts, offset)

    out = [f"「{old}」在檔案中出現 {len(starts)} 處，無法確定要替換哪一處，本次沒有修改任何內容。",
           "請在 old 中加入前後幾行的周圍程式碼（使 old 在檔案中唯一），再重新執行。各處匹配及周圍程式碼如下："]
    for i, st in enumerate(starts[:MAX_CANDIDATES], 1):
        first = line_of(st)
        last = line_of(st + max(len(old) - 1, 0))
        lo = max(1, first - CONTEXT_LINES)
        hi = min(len(lines), last + CONTEXT_LINES)
        out.append(f"\n匹配 {i}（第 {first}~{last} 行）:")
        for n in range(lo, hi + 1):
            mark = ">" if first <= n <= last else " "
            out.append(f"{mark} {n} | {lines[n - 1].rstrip(chr(13) + chr(10))}")
    if len(starts) > MAX_CANDIDATES:
        out.append(f"\n（另有 {len(starts) - MAX_CANDIDATES} 處未列出）")
    return "\n".join(out)


@api("basic.=", {"path": "path", "old": "text", "new": "text"})
def basic_replace(ctx, path, old, new):
    """把檔案中唯一符合 old 的文字替換成 new。需先讀取且讀取後未被改過。
    old 只能是一般文字，必須與檔案內容完全一致（換行可寫 \\n，檔案是 CRLF 也會自動處理）。
    找不到或出現多處都不修改，並回報錯誤（多處時列出每處匹配的周圍程式碼）。
    成功時回傳修改區域的預覽（修改處前後幾行，含行號）與語法檢查結果。"""
    p = _target(ctx, path, "file")
    _check_fresh(ctx, p)
    doc = _load(p)
    old_n, new_n = _norm(old), _norm(new)
    if old_n == "":
        raise ApiError("old 不可為空")
    starts = _find_all(doc.text, old_n)
    if not starts and _is_numbered(old_n):          # AI 把 "N | " 行號前綴複製進 old：去除後再比對
        old_n = _strip_numbers(old_n)
        starts = _find_all(doc.text, old_n) if old_n else []
    if not starts:
        raise ApiError(f"檔案中找不到：{old!r}（請先用 API.basic.! 讀取實際內容，"
                       "確認 old 與檔案內容完全一致，包含空白與換行）")
    if len(starts) > 1:
        raise ApiError(_ambiguous_message(doc.text, old_n, starts))
    st = starts[0]
    doc.text = doc.text[:st] + new_n + doc.text[st + len(old_n):]
    _commit(ctx, p, doc)
    first, last, preview = _preview(doc.text, st, len(new_n))
    msg = f"已替換 1 處（第 {first}~{last} 行）"
    warn = _syntax_warning(p, doc.text)
    if warn:
        msg += f"；警告：{warn}"
    return {"status": "OK", "message": msg, "preview": preview}


@api("basic.=*", {"path": "path", "old": "list:text", "new": "list:text"})
def basic_multi_replace(ctx, path, old, new):
    """一次替換同一檔案的多處文字：old[i] 換成 new[i]，依序套用（後面的組別以前面的結果為準）。
    每組 old 都必須在當時的內容中唯一匹配；任一組找不到或出現多處，整個操作都不寫入（檔案維持原狀）。
    所有組別都成功後才一次寫回（原子寫入）。需先讀取且讀取後未被改過。
    成功時回傳修改區域的預覽與語法檢查結果。"""
    p = _target(ctx, path, "file")
    _check_fresh(ctx, p)
    if not old:
        raise ApiError("至少需要一組 old / new")
    if len(old) != len(new):
        raise ApiError(f"old 與 new 組數不一致（old {len(old)} 組，new {len(new)} 組）；未修改任何內容")
    doc = _load(p)
    text = doc.text
    spans: list[list[int]] = []          # 已套用的修改：[起點, 新文字長度]，後續修改會更新起點
    for i, (o, n) in enumerate(zip(old, new), start=1):
        o_n, n_n = _norm(o), _norm(n)
        if o_n == "":
            raise ApiError(f"第 {i} 組 old 不可為空；未修改任何內容")
        starts = _find_all(text, o_n)
        if not starts and _is_numbered(o_n):        # 同 basic.=：去除複製進來的 "N | " 行號前綴
            o_n = _strip_numbers(o_n)
            starts = _find_all(text, o_n) if o_n else []
        if not starts:
            raise ApiError(f"第 {i} 組找不到：{o!r}；未修改任何內容（請先用 API.basic.! 讀取，"
                           "確認 old 與目前內容完全一致，包含空白與換行）")
        if len(starts) > 1:
            raise ApiError(f"第 {i} 組 " + _ambiguous_message(text, o_n, starts))
        st = starts[0]
        text = text[:st] + n_n + text[st + len(o_n):]
        delta = len(n_n) - len(o_n)
        for span in spans:
            if span[0] > st:
                span[0] += delta
        spans.append([st, len(n_n)])
    # 全部成功才寫回；_commit 本身也是先寫暫存檔再取代，中途失敗不會損毀原檔
    doc.text = text
    _commit(ctx, p, doc)
    lo = min(s for s, _ in spans)
    hi = max(s + ln for s, ln in spans)
    first, last, preview = _preview(text, lo, hi - lo)
    msg = f"已完成 {len(old)} 處替換（第 {first}~{last} 行）"
    warn = _syntax_warning(p, text)
    if warn:
        msg += f"；警告：{warn}"
    return {"status": "OK", "message": msg, "preview": preview}


def _unique_token(s: str) -> str:
    """產生不與檔案內容重複的結束標記（END- 前綴 + 隨機亂碼），標頭與結尾行使用完全相同的字串。"""
    while True:
        tok = "END-" + secrets.token_hex(6)
        if tok not in s:
            return tok


# ── basic：檔案 / 資料夾 ─────────────────────────────────────────────
@api("basic.++", {"dir": "path", "name": "raw", "text": "text"}, optional=("text",))
def basic_new_file(ctx, dir, name, text=None):
    """建立檔案；可選 text 直接寫入內容（省去再呼叫一次 API.basic.+）。"""
    d = _target(ctx, dir, "dir")
    t = _child(d, name)
    _new(t)
    t.touch()
    if text:
        t.write_bytes(_norm(text).encode("utf-8"))
    _mark_read(ctx, t)


@api("basic.--", {"path": "path"})
def basic_delete_file(ctx, path):
    p = _target(ctx, path, "file")
    p.unlink()


@api("basic.==", {"path": "path", "new": "raw"})
def basic_rename_file(ctx, path, new):
    p = _target(ctx, path, "file")
    t = _child(p.parent, new)
    _new(t)
    p.rename(t)
    _carry_read(ctx, p, t, is_dir=False, keep=False)


@api("basic.+++", {"dir": "path", "name": "raw"})
def basic_new_dir(ctx, dir, name):
    d = _target(ctx, dir, "dir")
    t = _child(d, name)
    _new(t)
    t.mkdir()


@api("basic.---", {"path": "path"})
def basic_delete_dir(ctx, path):
    p = _target(ctx, path, "dir")
    _guard(ctx, p)
    shutil.rmtree(p)


@api("basic.===", {"path": "path", "new": "raw"})
def basic_rename_dir(ctx, path, new):
    p = _target(ctx, path, "dir")
    _guard(ctx, p)
    t = _child(p.parent, new)
    _new(t)
    p.rename(t)
    _carry_read(ctx, p, t, is_dir=True, keep=False)


@api("basic.%", {"path": "path", "dir": "path", "name": "raw"}, optional=("name",))
def basic_copy_file(ctx, path, dir, name=None):
    """複製檔案到 dir；可選 name 指定新檔名，省略則保留原名。"""
    p = _target(ctx, path, "file")
    d = _target(ctx, dir, "dir")
    t = _child(d, name) if name is not None else d / p.name
    _new(t)
    shutil.copy2(p, t)
    _carry_read(ctx, p, t, is_dir=False, keep=True)


@api("basic.%%", {"path": "path", "dir": "path"})
def basic_copy_dir(ctx, path, dir):
    p = _target(ctx, path, "dir")
    _guard(ctx, p)
    d = _target(ctx, dir, "dir")
    _no_nest(p, d)
    t = d / p.name
    _new(t)
    shutil.copytree(p, t)
    _carry_read(ctx, p, t, is_dir=True, keep=True)


@api("basic.~", {"path": "path", "dir": "path"})
def basic_move_file(ctx, path, dir):
    p = _target(ctx, path, "file")
    d = _target(ctx, dir, "dir")
    t = d / p.name
    _new(t)
    shutil.move(str(p), str(t))
    _carry_read(ctx, p, t, is_dir=False, keep=False)


@api("basic.~~", {"path": "path", "dir": "path"})
def basic_move_dir(ctx, path, dir):
    p = _target(ctx, path, "dir")
    _guard(ctx, p)
    d = _target(ctx, dir, "dir")
    _no_nest(p, d)
    t = d / p.name
    _new(t)
    shutil.move(str(p), str(t))
    _carry_read(ctx, p, t, is_dir=True, keep=False)


# ── basic：搜尋 ──────────────────────────────────────────────────────
KMP_NOTE_FOUND = ("精確文字搜尋沒有結果，已改用 KMP 演算法搜尋（忽略大小寫與空白差異）。"
                  "以下結果的 mode 為 KMP，代表是近似匹配，請確認後再使用。")
KMP_NOTE_NONE = "精確文字搜尋沒有結果；已改用 KMP 演算法搜尋（忽略大小寫與空白差異），仍然沒有結果。"


def _kmp_table(pat: str) -> list[int]:
    fail = [0] * len(pat)
    k = 0
    for i in range(1, len(pat)):
        while k and pat[i] != pat[k]:
            k = fail[k - 1]
        if pat[i] == pat[k]:
            k += 1
        fail[i] = k
    return fail


def _kmp_find_all(text: str, pat: str) -> list[int]:
    """KMP 演算法：回傳 pat 在 text 中所有（可重疊）匹配的起始位置。"""
    if not pat:
        return []
    fail = _kmp_table(pat)
    out: list[int] = []
    k = 0
    for i, ch in enumerate(text):
        while k and ch != pat[k]:
            k = fail[k - 1]
        if ch == pat[k]:
            k += 1
        if k == len(pat):
            out.append(i - len(pat) + 1)
            k = fail[k - 1]
    return out


def _tolerant_form(s: str) -> tuple[str, list[int]]:
    """忽略大小寫，連續空白視為單一空白。回傳正規化字串，以及每個字元在原文中的位置。"""
    out: list[str] = []
    pos: list[int] = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch.isspace():
            j = i
            while j < n and s[j].isspace():
                j += 1
            out.append(" ")
            pos.append(i)
            i = j
            continue
        low = ch.lower()
        out.extend(low)
        pos.extend([i] * len(low))
        i += 1
    return "".join(out), pos


def _tolerant_hits(text: str, pattern: str, src: str) -> list[dict]:
    """以 KMP 在正規化後的文字中搜尋，並把匹配位置對應回原文（行號與原文字串）。"""
    norm_text, pos = _tolerant_form(text)
    norm_pat = _tolerant_form(pattern)[0].strip()
    if not norm_pat:
        return []
    out: list[dict] = []
    for st in _kmp_find_all(norm_text, norm_pat):
        end_norm = st + len(norm_pat) - 1
        start = pos[st]
        end = pos[end_norm]
        if text[end].isspace():
            while end < len(text) and text[end].isspace():
                end += 1
        else:
            end += 1
        l1 = text.count("\n", 0, start) + 1
        l2 = text.count("\n", 0, max(end - 1, start)) + 1
        out.append({"match": f"{l1}~{l2}", "text": text[start:end], "re": src, "mode": "KMP"})
    return out


@api("basic.?", {"path": "path", "text": "pat"})
def basic_search_file(ctx, path, text):
    """精確搜尋；一般文字沒有結果時改用 KMP 回退，結果第一筆會說明情況。"""
    p = _target(ctx, path, "file")
    body = _read_text(p)
    hits = _find(body, text.rx, text.src)
    if hits:
        meta = file_meta(p, body)
        return [{"path": rel_path(ctx, p), "re": h["re"], **meta, "match": h["match"], "text": h["text"]}
                for h in hits]
    if text.regex:
        return []
    fuzzy = _tolerant_hits(body, text.src, text.src)
    meta = file_meta(p, body)
    out: list[dict] = [{"status": "NOTE", "message": KMP_NOTE_FOUND if fuzzy else KMP_NOTE_NONE}]
    out += [{"path": rel_path(ctx, p), "re": f["re"], **meta, "match": f["match"], "text": f["text"],
             "mode": "KMP"} for f in fuzzy]
    return out


@api("basic.??", {"dir": "path", "text": "pat"})
def basic_search_text(ctx, dir, text):
    """精確搜尋所有檔案；全部沒有結果時改用 KMP 回退，結果第一筆會說明情況。"""
    d = _target(ctx, dir, "dir")
    docs: list[tuple[Path, str]] = []
    for f in sorted(d.rglob("*")):
        if not f.is_file():
            continue
        try:
            docs.append((f, _read_text(f)))
        except ApiError:
            continue                            # 二進位檔略過
    out: list[dict] = []
    for f, body in docs:
        hits = _find(body, text.rx, text.src)
        if hits:
            meta = file_meta(f, body)
            out += [{"path": rel_path(ctx, f), "re": h["re"], **meta, "match": h["match"], "text": h["text"]}
                    for h in hits]
    if out or text.regex:
        return out
    fuzzy: list[dict] = []
    for f, body in docs:
        hits = _tolerant_hits(body, text.src, text.src)
        if hits:
            meta = file_meta(f, body)
            fuzzy += [{"path": rel_path(ctx, f), "re": h["re"], **meta, "match": h["match"], "text": h["text"],
                       "mode": "KMP"} for h in hits]
    return [{"status": "NOTE", "message": KMP_NOTE_FOUND if fuzzy else KMP_NOTE_NONE}] + fuzzy


@api("basic.???", {"dir": "path", "text": "pat"})
def basic_search_names(ctx, dir, text):
    d = _target(ctx, dir, "dir")
    return [{"path": rel_path(ctx, f), "re": text.src, **entry_meta(f)}
            for f in sorted(d.rglob("*")) if text.rx.search(f.name)]


# ── basic：閱讀 ──────────────────────────────────────────────────────
@api("basic.!", {"path": "path", "line1": "int", "line2": "int"})
def basic_read_lines(ctx, path, line1, line2):
    """讀取檔案並記錄讀取狀態（之後才能修改）。內容超過上限時分段，末尾提示下一段的起始行；
    結束亂碼一定是最後一行。回傳純文字：[路徑] line/char/size END:"亂碼" → "行號 | 內容" → (提示) → 亂碼。"""
    p = _target(ctx, path, "file")
    doc = _load(p)
    s = doc.text
    lines = LINE_RE.findall(s) or [""]
    total = len(lines)
    end = total if line2 == -1 else min(line2, total)
    if not 1 <= line1 <= total or end < line1:
        raise ApiError(f"行數範圍不正確（共 {total} 行；line2 可寫 -1 表示最後一行）")
    _mark_read(ctx, p)
    token = _unique_token(s)
    meta = file_meta(p, s)
    rel = rel_path(ctx, p)
    head = f'[{rel}] line:{meta["line"]} char:{meta["char"]} size:{meta["size"]} END:"{token}"'
    budget = READ_MAX_CHARS - len(head) - len(token) - 160
    rows: list[str] = []
    used = 0
    last = line1 - 1
    for n in range(line1, end + 1):
        row = f"{n} | {lines[n - 1].rstrip(chr(13) + chr(10))}"
        if len(row) + 1 > budget - used:
            if rows:
                break
            row = row[:max(budget - 1, 0)] + "…(本行過長，已截斷)"
        rows.append(row)
        used += len(row) + 1
        last = n
    parts = [head] + rows
    if last < end:
        parts.append(f'…(尚未顯示完，下一段請用 API.basic.!(path="{rel}", line1={last + 1}, line2=-1) 繼續讀取)')
    parts.append(token)
    return RawText("\n".join(parts))


@api("basic.!!", {"dir": "path", "low": "int", "high": "int"}, optional=("low", "high"))
def basic_list_files(ctx, dir, low=1, high=-1):
    d = _target(ctx, dir, "dir")
    lo, hi, items = _page(_children(d, True), low, high)
    return {"#low": lo, "#high": hi,
            "items": [{"dir": rel_path(ctx, d), "name": f.name, **file_meta(f)} for f in items]}


@api("basic.!!!", {"dir": "path", "low": "int", "high": "int"}, optional=("low", "high"))
def basic_list_dirs(ctx, dir, low=1, high=-1):
    d = _target(ctx, dir, "dir")
    lo, hi, items = _page(_children(d, False), low, high)
    return {"#low": lo, "#high": hi,
            "items": [{"dir": rel_path(ctx, d), "name": f.name, **folder_meta(f)} for f in items]}


# ── basic：PowerShell（無視窗、可即時看輸出）─────────────────────────
@api("basic.#+", {"id": "int"})
def basic_shell_create(ctx, id):
    if id in ctx.sessions and ctx.sessions[id].alive():
        raise ApiError(f"編號 {id} 的 PowerShell 環境已存在")
    s = PsSession(ctx.root)
    ctx.sessions[id] = s
    for line in s.startup_lines:                 # 啟動時的編碼模式，顯示給用戶看
        ctx.on_output(line)


@api("basic.#=", {"id": "int", "cmd": "text"})
def basic_shell_run(ctx, id, cmd):
    s = ctx.sessions.get(id)
    if s is None or not s.alive():
        raise ApiError(f"找不到編號 {id} 的 PowerShell 環境，請先使用 API.basic.#+")
    _syntax_check(cmd)
    lines = s.run(cmd, ctx.on_output)
    return {"status": "OK", "message": _clip("\n".join(lines))}


@api("basic.#-", {"id": "int"})
def basic_shell_kill(ctx, id):
    s = ctx.sessions.pop(id, None)
    if s is None:
        raise ApiError(f"找不到編號 {id} 的 PowerShell 環境")
    s.kill()


# ── basic：PowerShell 環境（頻道）搜尋與列出 ─────────────────────────
@api("basic.#?", {"text": "pat"}, title="搜尋 PowerShell 環境（編號符合 {text}）")
def basic_search_channels(ctx, text):
    return [{"id": cid, "alive": ctx.sessions[cid].alive()}
            for cid in sorted(ctx.sessions) if text.rx.search(str(cid))]


@api("basic.#!", {"low": "int", "high": "int"}, title="列出 PowerShell 環境編號（第 {low} 個到{high_text}）")
def basic_list_channels(ctx, low, high):
    ids = sorted(ctx.sessions)
    lo, hi, picked = _page(ids, low, high)
    return {"#low": lo, "#high": hi,
            "items": [{"id": cid, "alive": ctx.sessions[cid].alive()} for cid in picked]}


# ── basic：程序 ──────────────────────────────────────────────────────
URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")


def _is_pathlike(s: str) -> bool:
    """含有路徑符號（\\ 或 /）、以 # 開頭，或為磁碟路徑（C:...）的字串。"""
    return "\\" in s or "/" in s or s.startswith("#") or bool(re.match(r"^[A-Za-z]:", s))


def _split_program(ctx: Ctx, text: str) -> tuple[str, list[str]]:
    """把 API.basic./+ 的 process 拆成 (程式, 參數列表)。

    規則：
      - 開頭是引號：引號內為程式（可含空格），引號後面為參數。
      - 整段是存在的路徑（例如 C:\\Program Files\\x.exe 或 #\\app.exe）：整段當成程式，無參數。
      - 其他：第一個空白前為程式，後面為參數（參數支援引號包住含空格的值）。
    """
    s = text.strip()
    if not s:
        raise ApiError("程式名稱不可為空")
    if s[0] in "\"'":
        end = s.find(s[0], 1)
        if end == -1:
            raise ApiError("程式名稱的引號未閉合")
        prog, rest = s[1:end], s[end + 1:].strip()
    elif _is_pathlike(s) and _exists_in_root(ctx, s):
        prog, rest = s, ""
    else:
        parts = s.split(None, 1)
        prog, rest = parts[0], (parts[1] if len(parts) > 1 else "")
    args = []
    for tok in shlex.split(rest, posix=False) if rest else []:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'":
            tok = tok[1:-1]
        args.append(tok)
    return prog, args


def _exists_in_root(ctx: Ctx, s: str) -> bool:
    try:
        return resolve_path(ctx, s).is_file()
    except ApiError:
        return False


def _resolve_program(ctx: Ctx, prog: str) -> str:
    """找出要執行的程式：路徑 → 工作根目錄內的檔案；裸名稱 → PATH，再找工作資料夾。"""
    if _is_pathlike(prog):
        p = resolve_path(ctx, prog)                 # 路徑必須位於工作根目錄內（與其他路徑參數一致）
        if not p.is_file():
            raise ApiError(f"找不到程式: {prog}")
        return str(p)
    found = shutil.which(prog)                      # 會處理 PATHEXT，例如 notepad → notepad.exe
    if found:
        return found
    local_file = ctx.root / prog
    if local_file.is_file():
        return str(local_file)
    raise ApiError(
        f"找不到程式「{prog}」：請使用 PATH 中的程式名稱（如 notepad），"
        f"或工作資料夾內的路徑（如 #\\{prog}）"
    )


@api("basic./+", {"process": "raw"})
def basic_start_process(ctx, process):
    target = process.strip()
    if URL_RE.match(target):                       # 網址：用預設瀏覽器開啟
        if not target.lower().startswith(("http://", "https://")):
            raise ApiError("只支援 http:// 或 https:// 網址")
        starter = getattr(os, "startfile", None)   # Windows
        if starter is not None:
            starter(target)
        elif not webbrowser.open(target):
            raise ApiError("無法開啟瀏覽器")
        return {"status": "OK", "message": f"已在瀏覽器開啟 {target}"}
    prog, args = _split_program(ctx, process)
    exe = _resolve_program(ctx, prog)
    try:
        p = subprocess.Popen([exe, *args], cwd=str(ctx.root), stdin=None, stdout=None, stderr=None)
    except OSError as e:
        raise ApiError(f"無法啟動 {prog}: {e}") from e
    return {"status": "OK", "message": f"已啟動，PID {p.pid}"}


@api("basic./-", {"process": "any", "force": "bool"}, optional=("force",))
def basic_kill_process(ctx, process, force=False):
    args: list[str] = []
    if isinstance(process, int) or str(process).isdigit():
        args += ["/PID", str(process)]
    else:
        args += ["/IM", str(process)]
    if force:
        args.append("/F")
    rc, out, err, _ = capture_process(
        local["taskkill"][tuple(args)],
        stdin=None, stdout=PIPE, stderr=PIPE,
        text=True, errors="replace", creationflags=CREATE_NO_WINDOW,
    )
    out, err = out or "", err or ""
    if rc != 0:
        raise ApiError((out + err).strip() or "結束進程失敗")
    return {"status": "OK", "message": out.strip()}


# ── extra：excel（由 path 指定工作根目錄內的活頁簿）───────────────
def _xl_path(ctx: Ctx, path: str) -> Path:
    """解析並驗證 Excel 活頁簿路徑；路徑必須位於工作根目錄內。"""
    p = resolve_path(ctx, path)
    if p == ctx.root:
        raise ApiError("Excel 活頁簿路徑必須指向檔案，不可使用工作根目錄本身")
    if p.suffix.lower() not in (".xlsx", ".xlsm"):
        raise ApiError("Excel 活頁簿只支援 .xlsx 或 .xlsm 檔案")
    if not p.parent.is_dir():
        raise ApiError(f"Excel 活頁簿所在資料夾不存在: {rel_path(ctx, p.parent)}")
    if p.exists() and not p.is_file():
        raise ApiError(f"Excel 活頁簿路徑不是檔案: {path}")
    return p


def _xl_open(ctx: Ctx, path: str, create: bool = False):
    from zipfile import BadZipFile

    import openpyxl
    from openpyxl.utils.exceptions import InvalidFileException

    p = _xl_path(ctx, path)
    if p.exists():
        try:
            wb = openpyxl.load_workbook(p, keep_vba=p.suffix.lower() == ".xlsm")
        except (OSError, ValueError, BadZipFile, InvalidFileException) as e:
            raise ApiError(f"無法開啟 Excel 活頁簿 {path}: {e}") from e
        return wb, p, False
    if not create:
        raise ApiError(
            f"找不到 Excel 活頁簿: {path}；請先使用 API.extra.xl.+(path=..., name=...) 建立分頁"
        )
    return openpyxl.Workbook(), p, True


def _xl_sheet(wb, name: str):
    if name not in wb.sheetnames:
        raise ApiError(f"找不到分頁: {name}")
    return wb[name]


def _xl_matches(ws, rx: re.Pattern, pattern: str, label: str | None = None) -> list[dict]:
    out = []
    for row in ws.iter_rows():
        for cell in row:
            if cell.value is not None and rx.search(str(cell.value)):
                pos = cell.coordinate if label is None else f"{label} : {cell.coordinate}"
                out.append({"pos": pos, "val": cell.value, "re": pattern})
    return out


@api("extra.xl.=", {
    "path": "path", "sheet": "raw", "pos": "raw", "val": "text",
    "color": "raw", "bold": "bool", "size": "int",
}, optional=("color", "bold", "size"))
def xl_set_cell(ctx, path, sheet, pos, val, color=None, bold=None, size=None):
    """寫入儲存格；color、bold、size 可省略，省略時保留原本的設定。"""
    from copy import copy

    from openpyxl.styles import PatternFill

    wb, p, _ = _xl_open(ctx, path)
    try:
        ws = _xl_sheet(wb, sheet)
        try:
            cell = ws[pos]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise ApiError(f"無效的格子位置: {pos}") from e
        if color is not None and not re.fullmatch(r"#?[0-9A-Fa-f]{6}", color):
            raise ApiError("顏色格式需為 #XXXXXX")
        if size is not None and (size < 1 or size > 409):
            raise ApiError("字型大小必須介於 1 到 409")
        cell.value = val
        if color is not None:
            cell.fill = PatternFill(fill_type="solid", fgColor="FF" + color.lstrip("#").upper())
        if bold is not None or size is not None:
            font = copy(cell.font)
            if bold is not None:
                font.bold = bold
            if size is not None:
                font.size = size
            cell.font = font
        try:
            wb.save(p)
        except (OSError, ValueError) as e:
            raise ApiError(f"無法儲存 Excel 活頁簿 {path}: {e}") from e
    finally:
        wb.close()


@api("extra.xl.+", {"path": "path", "name": "raw"})
def xl_add_sheet(ctx, path, name):
    check_name(name)
    wb, p, is_new = _xl_open(ctx, path, create=True)
    try:
        if is_new:
            wb.active.title = name
        else:
            if name in wb.sheetnames:
                raise ApiError(f"分頁已存在: {name}")
            wb.create_sheet(name)
        try:
            wb.save(p)
        except (OSError, ValueError) as e:
            raise ApiError(f"無法儲存 Excel 活頁簿 {path}: {e}") from e
    finally:
        wb.close()


@api("extra.xl.-", {"path": "path", "name": "raw"})
def xl_remove_sheet(ctx, path, name):
    wb, p, _ = _xl_open(ctx, path)
    try:
        ws = _xl_sheet(wb, name)
        if len(wb.sheetnames) == 1:
            raise ApiError("不可刪除最後一個分頁")
        wb.remove(ws)
        try:
            wb.save(p)
        except (OSError, ValueError) as e:
            raise ApiError(f"無法儲存 Excel 活頁簿 {path}: {e}") from e
    finally:
        wb.close()


@api("extra.xl.==", {"path": "path", "name": "raw", "new": "raw"})
def xl_rename_sheet(ctx, path, name, new):
    check_name(new)
    wb, p, _ = _xl_open(ctx, path)
    try:
        ws = _xl_sheet(wb, name)
        if new in wb.sheetnames:
            raise ApiError(f"分頁已存在: {new}")
        ws.title = new
        try:
            wb.save(p)
        except (OSError, ValueError) as e:
            raise ApiError(f"無法儲存 Excel 活頁簿 {path}: {e}") from e
    finally:
        wb.close()


@api("extra.xl.!", {
    "path": "path", "name": "raw", "col1": "raw", "row1": "int",
    "col2": "raw", "row2": "int",
})
def xl_read_range(ctx, path, name, col1, row1, col2, row2):
    from openpyxl.utils import column_index_from_string

    wb, _, _ = _xl_open(ctx, path)
    try:
        ws = _xl_sheet(wb, name)
        try:
            c1, c2 = sorted((column_index_from_string(col1.upper()), column_index_from_string(col2.upper())))
        except ValueError as e:
            raise ApiError("欄位代號不正確") from e
        if row1 < 1 or row2 < 1:
            raise ApiError("列號必須大於或等於 1")
        r1, r2 = sorted((row1, row2))
        return [
            {"pos": cell.coordinate, "val": cell.value}
            for row in ws.iter_rows(min_row=r1, max_row=r2, min_col=c1, max_col=c2)
            for cell in row
        ]
    finally:
        wb.close()


@api("extra.xl.!", {"path": "path", "name": "raw", "range": "raw"})
def xl_read_range_addr(ctx, path, name, range):
    """以範圍字串讀取，例如 "A1:C5" 或單一格 "A1"（等同於 col1/row1/col2/row2 寫法）。"""
    m = re.fullmatch(r"\s*([A-Za-z]{1,3})(\d+)\s*(?::\s*([A-Za-z]{1,3})(\d+)\s*)?", range or "")
    if not m:
        raise ApiError("範圍格式不正確，請寫成 A1:C5 或單一格 A1")
    c1, r1 = m.group(1), int(m.group(2))
    c2 = m.group(3) or c1
    r2 = int(m.group(4)) if m.group(4) else r1
    return xl_read_range(ctx, path, name, c1, r1, c2, r2)


@api("extra.xl.?", {"path": "path", "name": "raw", "re": "raw"})
def xl_find(ctx, path, name, re):
    rx = _compile(re)
    wb, _, _ = _xl_open(ctx, path)
    try:
        return _xl_matches(_xl_sheet(wb, name), rx, re)
    finally:
        wb.close()


@api("extra.xl.??", {"path": "path", "re": "raw"})
def xl_find_all(ctx, path, re):
    rx = _compile(re)
    wb, _, _ = _xl_open(ctx, path)
    try:
        out: list[dict] = []
        for ws in wb.worksheets:
            out += _xl_matches(ws, rx, re, label=ws.title)
        return out
    finally:
        wb.close()


# ── extra：壓縮（AES 加密）───────────────────────────────────────────
@api("extra.zip+", {"path": "path", "password": "raw"})
def zip_create(ctx, path, password):
    import pyzipper
    src = _target(ctx, path)
    _guard(ctx, src)
    dest = src.parent / (src.name + ".zip")
    _new(dest)
    with pyzipper.AESZipFile(dest, "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES) as zf:
        zf.setpassword(password.encode("utf-8"))
        if src.is_file():
            zf.write(src, src.name)
        else:
            for f in sorted(src.rglob("*")):
                if f.is_file():
                    zf.write(f, f.relative_to(src.parent).as_posix())


def _unique_child_dir(parent: Path, base: str) -> Path:
    """在 parent 下找一個不存在的資料夾名稱；同一秒內重複時加上 (2)、(3)…。"""
    p, n = parent / base, 2
    while p.exists():
        p = parent / f"{base} ({n})"
        n += 1
    return p


@api("extra.zip-", {"path": "path", "password": "raw", "dir": "path"}, optional=("dir",))
def zip_extract(ctx, path, password, dir=None):
    """解壓到 dir（省略則為壓縮檔所在資料夾）。目的資料夾為空就直接解壓進去；
    不是空的，就在裡面建立 unzip-yyyy-mm-dd hh-mm-ss 資料夾，解壓到該資料夾中。"""
    import pyzipper
    from datetime import datetime

    src = _target(ctx, path, "file")
    base = _target(ctx, dir, "dir") if dir is not None else src.parent
    created = False
    if any(base.iterdir()):                              # 非空：建立時間戳資料夾
        out = _unique_child_dir(base, datetime.now().strftime("unzip-%Y-%m-%d %H-%M-%S"))
        out.mkdir()
        created = True
    else:
        out = base
    out_real = out.resolve()
    try:
        with pyzipper.AESZipFile(src) as zf:
            zf.setpassword(password.encode("utf-8"))
            # 先用第一個檔案驗證密碼（錯誤密碼會在這裡拋出 RuntimeError），再做覆蓋檢查
            for info in zf.infolist():
                if not info.is_dir():
                    with zf.open(info) as probe:
                        probe.read(1)
                    break
            for name in zf.namelist():
                target = (out / name).resolve()
                if not target.is_relative_to(out_real) or not target.is_relative_to(ctx.root):
                    raise ApiError(f"壓縮檔內含超出解壓資料夾的路徑，已取消: {name}")
                if target.exists():
                    raise ApiError(f"解壓會覆蓋既有檔案，已取消: {name}")
            zf.extractall(out)
    except RuntimeError as e:                    # pyzipper 密碼錯誤會拋 RuntimeError
        if created:
            shutil.rmtree(out, ignore_errors=True)
        raise ApiError("解壓失敗，密碼錯誤或壓縮檔損壞") from e
    except Exception:
        if created:
            shutil.rmtree(out, ignore_errors=True)  # 失敗時不留下空的時間戳資料夾
        raise


# ── extra：其他（下載 / 寄信 / 屬性）──────────────────────────────────
@api("extra.other.web.dl", {"url": "raw", "path": "path"})
def web_download(ctx, url, path):
    import httpx
    if not url.lower().startswith(("http://", "https://")):
        raise ApiError("網址必須以 http:// 或 https:// 開頭")
    dest = resolve_path(ctx, path)
    _guard(ctx, dest)
    _new(dest)
    if not dest.parent.is_dir():
        raise ApiError("目標資料夾不存在")
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=60) as r:
            r.raise_for_status()
            with dest.open("wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
    except httpx.HTTPError as e:
        dest.unlink(missing_ok=True)
        raise ApiError(f"下載失敗: {e}") from e


@api("extra.other.mail.send", {"mail": "raw", "text": "text", "html": "text", "file": "list:path"},
     optional=("html", "file"))
def mail_send(ctx, mail, text, html=None, file=None):
    user = os.environ.get("MAIL_USER", "").strip()
    pwd = os.environ.get("TOKEN", "").strip()
    if not user or not pwd:
        raise ApiError("尚未設定 .env 的 MAIL_USER 與 TOKEN")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = user, mail, "AI Agent 通知"
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    for raw in file or []:
        p = _target(ctx, raw, "file")
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        maintype, subtype = ctype.split("/", 1)
        msg.add_attachment(p.read_bytes(), maintype=maintype, subtype=subtype, filename=p.name)
    try:
        with smtplib.SMTP_SSL(MAIL_SMTP_HOST, MAIL_SMTP_PORT, timeout=60) as s:
            s.login(user, pwd)
            s.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        raise ApiError(f"寄信失敗: {e}") from e


def _attr_get(p: Path) -> int:
    k32 = ctypes.windll.kernel32
    k32.GetFileAttributesW.restype = ctypes.c_uint32
    v = k32.GetFileAttributesW(str(p))
    if v == ATTR_INVALID:
        raise ApiError(f"無法讀取屬性: {p.name}")
    return v


def _attr_row(ctx: Ctx, p: Path) -> dict:
    v = _attr_get(p)
    return {"path": rel_path(ctx, p), **entry_meta(p),
            "hiden": bool(v & ATTR_HIDDEN), "ro": bool(v & ATTR_READONLY)}


@api("extra.other.attr.=", {"path": "path", "hiden": "bool", "ro": "bool"}, optional=("hiden", "ro"))
def attr_set(ctx, path, hiden=None, ro=None):
    p = _target(ctx, path)
    v = _attr_get(p)
    if hiden is not None:
        v = (v | ATTR_HIDDEN) if hiden else (v & ~ATTR_HIDDEN)
    if ro is not None:
        v = (v | ATTR_READONLY) if ro else (v & ~ATTR_READONLY)
    if not ctypes.windll.kernel32.SetFileAttributesW(str(p), v):
        raise ApiError("設定屬性失敗")


@api("extra.other.attr.!", {"path": "path"})
def attr_read(ctx, path):
    p = _target(ctx, path)
    v = _attr_get(p)
    return {**entry_meta(p), "hiden": bool(v & ATTR_HIDDEN), "ro": bool(v & ATTR_READONLY)}


@api("extra.other.attr.!!", {"dir": "path"})
def attr_read_files(ctx, dir):
    d = _target(ctx, dir, "dir")
    return [_attr_row(ctx, f) for f in _children(d, True)]


@api("extra.other.attr.!!!", {"dir": "path"})
def attr_read_dirs(ctx, dir):
    d = _target(ctx, dir, "dir")
    return [_attr_row(ctx, f) for f in _children(d, False)]
