"""HTTP client for the DeepSeek web chat endpoints captured in the HAR.

主要能力：
- chat_stream()：串流送出訊息，逐段回呼 (kind, text)，kind 為 "thinking"（思考過程）或 "response"（回答）
- chat()：與舊版相同，只回傳最終回答文字
- get/set_parent_message_id()：讓程式重啟後仍能接續同一段對話
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import requests

from .exceptions import AuthenticationError, ChatError, RateLimitError
from .pow import make_pow_header

log = logging.getLogger("chat")

# DeepSeek 回傳這些代碼時代表登入憑證無效或過期
AUTH_ERROR_CODES = {40003}

DeltaCallback = Callable[[str, str], None]   # (kind, piece)；kind = "thinking" | "response"
PhaseCallback = Callable[[str], None]        # phase = "pow" | "stream"

_FRAGMENT_CONTENT_RE = re.compile(r"^response/fragments/(-?\d+)/content$")
# 搜尋 fragment 中可能放置搜尋結果清單的欄位名稱
_SEARCH_LIST_KEYS = ("results", "search_results", "references", "docs", "items")


def _search_identity(item: Any) -> str:
    """搜尋結果的識別碼：優先用網址，其次標題或 id。無法識別的項目回傳空字串。"""
    if isinstance(item, str):
        return item.strip()
    if not isinstance(item, dict):
        return ""
    for key in ("url", "link", "id", "title"):
        val = item.get(key)
        if isinstance(val, (str, int)) and str(val).strip():
            return str(val).strip()
    return ""


@dataclass
class ChatResult:
    text: str        # 最終回答（RESPONSE）
    thinking: str    # 思考過程（THINK）；未開啟思考模式時為空字串
    search_count: int = 0   # 本次回覆實際搜尋到的網頁數（未開啟網頁搜尋時為 0）


class _StreamParser:
    """把 DeepSeek SSE 封包轉成 (kind, text)。

    DeepSeek 把內容拆成 fragments，每個 fragment 有 type（THINK / RESPONSE / 其他）。
    封包有三種形式，都要處理：
    1. 快照：{"v": {"response": {"message_id", "fragments": [...]}}}
    2. 片段清單：{"p": "response/fragments", "v": [...]}（可能帶 o=APPEND，也可能沒有 o，代表整批替換）
    3. 增量文字：{"p": "response/fragments/{index}/content", "o": "APPEND", "v": "..."}（index -1 = 最後一個）
       以及不帶路徑的純文字 token（歸到最後一個 fragment）

    每個 fragment 記錄「已送出的字元數」(emitted)：清單重送內容時只送出尚未送出的部分，
    避免重複，也能正確判斷每段文字屬於思考還是回答。
    """

    def __init__(self) -> None:
        self.response_message_id: int | None = None
        self.kinds: list[str] = []        # fragment 索引 → "thinking" | "response" | "other"
        self.emitted: list[int] = []      # fragment 索引 → 已送出的字元數
        self.search_seen: set[str] = set()  # 已見過的搜尋結果（網址或識別碼），用來去重計數

    @property
    def search_count(self) -> int:
        return len(self.search_seen)

    def _collect_search(self, frag: Any) -> None:
        """若 fragment 是搜尋類型，記錄其中每一筆搜尋結果。"""
        if not isinstance(frag, dict) or "SEARCH" not in str(frag.get("type") or "").upper():
            return
        for key in _SEARCH_LIST_KEYS:
            items = frag.get(key)
            if isinstance(items, list):
                for item in items:
                    ident = _search_identity(item)
                    if ident:
                        self.search_seen.add(ident)

    def collect_search_event(self, data: dict) -> None:
        """獨立的搜尋事件：結果清單可能直接放在封包內，或放在 v / fragment 中。"""
        for key in _SEARCH_LIST_KEYS:
            items = data.get(key)
            if isinstance(items, list):
                for item in items:
                    ident = _search_identity(item)
                    if ident:
                        self.search_seen.add(ident)
        self._scan_search({"v": data.get("v", data)})

    def _scan_search(self, payload: Any) -> None:
        """掃描一個 SSE 封包中的搜尋 fragment（快照、片段清單、單一片段三種形式）。"""
        value = payload.get("v")
        path = payload.get("p")
        frags: list = []
        if isinstance(value, dict) and isinstance(value.get("response"), dict):
            frags = value["response"].get("fragments") or []
        elif path == "response/fragments" and isinstance(value, list):
            frags = value
        elif isinstance(value, dict):
            frags = [value]
        for frag in frags:
            self._collect_search(frag)

    @staticmethod
    def _kind(frag_type: Any) -> str:
        t = str(frag_type or "").upper()
        if t == "THINK":
            return "thinking"
        if t == "RESPONSE":
            return "response"
        return "other"

    def _resolve(self, idx: int) -> int | None:
        if -len(self.kinds) <= idx < len(self.kinds):
            return idx % len(self.kinds)
        return None

    def _reconcile(self, frags: Any, emit_content: bool) -> list[tuple[str, str]]:
        """以完整片段清單重新對齊 kinds / emitted，只送出尚未送出的文字。"""
        out: list[tuple[str, str]] = []
        new_kinds: list[str] = []
        new_emitted: list[int] = []
        for i, frag in enumerate(frags or []):
            if not isinstance(frag, dict):
                new_kinds.append("other")
                new_emitted.append(0)
                continue
            kind = self._kind(frag.get("type"))
            content = frag.get("content") if isinstance(frag.get("content"), str) else ""
            done = self.emitted[i] if i < len(self.emitted) else 0
            new_kinds.append(kind)
            new_emitted.append(max(done, len(content)))
            if emit_content and kind != "other" and len(content) > done:
                out.append((kind, content[done:]))
        self.kinds, self.emitted = new_kinds, new_emitted
        return out

    def _delta(self, idx: int | None, text: str) -> list[tuple[str, str]]:
        if idx is None:
            kind = "response"
        else:
            kind = self.kinds[idx]
        if kind == "other":
            return []
        if idx is not None:
            self.emitted[idx] += len(text)
        return [(kind, text)]

    def feed(self, payload: Any) -> list[tuple[str, str]]:
        if not isinstance(payload, dict):
            return []

        self._scan_search(payload)
        value = payload.get("v")
        path = payload.get("p")
        op = payload.get("o")

        # 1) 快照
        if isinstance(value, dict) and isinstance(value.get("response"), dict):
            resp = value["response"]
            snapshot_mid = resp.get("message_id")
            belongs = snapshot_mid is None or snapshot_mid == self.response_message_id
            return self._reconcile(resp.get("fragments"), emit_content=belongs)

        # 2) 片段清單：APPEND 為新增；沒有 o 或其他 op 視為整批替換
        if path == "response/fragments" and isinstance(value, list):
            if op == "APPEND":
                out: list[tuple[str, str]] = []
                for frag in value:
                    if not isinstance(frag, dict):
                        continue
                    kind = self._kind(frag.get("type"))
                    content = frag.get("content") if isinstance(frag.get("content"), str) else ""
                    self.kinds.append(kind)
                    self.emitted.append(len(content))
                    if kind != "other" and content:
                        out.append((kind, content))
                return out
            return self._reconcile(value, emit_content=True)

        # 3) 增量文字（指定 fragment）
        if isinstance(path, str) and op == "APPEND" and isinstance(value, str):
            m = _FRAGMENT_CONTENT_RE.match(path)
            if m:
                idx = self._resolve(int(m.group(1)))
                return self._delta(idx, value)
            if path.endswith("/content"):
                return self._delta(self._resolve(-1), value)
            return []

        # 4) 不帶路徑的純文字 token，歸到最後一個 fragment
        if isinstance(value, str) and not isinstance(path, str):
            return self._delta(self._resolve(-1), value)
        return []


class ChatClient:
    """A small client for creating, messaging, and deleting DeepSeek chats."""

    BASE_URL = "https://chat.deepseek.com"
    CREATE_SESSION_PATH = "/api/v0/chat_session/create"
    DELETE_SESSION_PATH = "/api/v0/chat_session/delete"
    POW_PATH = "/api/v0/chat/create_pow_challenge"
    COMPLETION_PATH = "/api/v0/chat/completion"

    def __init__(
        self,
        *,
        cookie: str | None = None,
        token: str | None = None,
        base_url: str | None = None,
        timeout: float = 180.0,
        locale: str = "zh_CN",
        client_version: str = "2.8.0",
        device_id: str | None = None,
        shumei_device_id: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        self.base_url = (base_url or self.BASE_URL).rstrip("/")
        self.timeout = timeout
        self._active_chat_id: str | None = None
        self._parent_message_ids: dict[str, int | None] = {}
        self._http = requests.Session()

        self.device_id = device_id or str(uuid.uuid4())
        # A local random identifier is used by the web client for this field.
        self.shumei_device_id = shumei_device_id or base64.b64encode(os.urandom(40)).decode("ascii")

        headers = {
            "Accept": "*/*",
            "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            "Content-Type": "application/json",
            "Origin": self.base_url,
            "User-Agent": user_agent or (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "X-Client-Bundle-Id": "com.deepseek.chat",
            "X-Client-Locale": locale,
            "X-Client-Platform": "web",
            "X-Client-Timezone-Offset": "28800",
            "X-Client-Version": client_version,
            "X-Device-Id": self.device_id,
            "X-Device-Model": "",
        }
        if cookie:
            # Cookie must come from the caller's own authenticated browser session.
            headers["Cookie"] = cookie.strip()
        if token:
            # 網頁版登入後使用的 Bearer Token（瀏覽器 localStorage 的 userToken）
            headers["Authorization"] = f"Bearer {token.strip().strip(chr(34))}"
        self._http.headers.update(headers)

    # ── 基本工具 ──────────────────────────────────────────────
    @property
    def current_chat_id(self) -> str | None:
        """The most recently created chat ID, if one exists."""
        return self._active_chat_id

    def get_parent_message_id(self, chat_id: str) -> int | None:
        return self._parent_message_ids.get(chat_id)

    def set_parent_message_id(self, chat_id: str, message_id: int | None) -> None:
        """從外部（例如持久化的對話檔）還原 parent_message_id，讓重啟後能接續對話。"""
        if message_id is None:
            self._parent_message_ids.pop(chat_id, None)
        else:
            self._parent_message_ids[chat_id] = int(message_id)

    def close(self) -> None:
        self._http.close()

    def _referer(self, chat_id: str | None = None) -> str:
        if chat_id:
            return f"{self.base_url}/a/chat/s/{chat_id}"
        return f"{self.base_url}/"

    def _post_json(self, path: str, payload: dict[str, Any], *, chat_id: str | None = None) -> dict[str, Any]:
        try:
            response = self._http.post(
                self.base_url + path,
                json=payload,
                headers={"Referer": self._referer(chat_id)},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise ChatError(f"連線 DeepSeek 失敗：{exc}") from exc

        if response.status_code in (401, 403):
            raise AuthenticationError(
                "DeepSeek 拒絕了請求（401/403）。請確認登入狀態；必要時在 .env 設定 DEEPSEEK_COOKIE。"
            )
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            raise ChatError(f"HTTP {response.status_code}: {response.text[:500]}") from exc

        try:
            result = response.json()
        except ValueError as exc:
            raise ChatError(f"API 回傳的不是 JSON：{response.text[:300]}") from exc

        self._check_envelope(result)
        return result

    @staticmethod
    def _check_envelope(result: dict[str, Any]) -> None:
        code = result.get("code", 0)
        data = result.get("data") or {}
        if code in AUTH_ERROR_CODES or data.get("biz_code") in AUTH_ERROR_CODES:
            raise AuthenticationError(f"DeepSeek 登入憑證無效（code={code}）：{result.get('msg', '')}")
        if code not in (0, None):
            raise ChatError(f"DeepSeek API 錯誤（code={code}）：{result.get('msg', '')}")
        data = result.get("data") or {}
        biz_code = data.get("biz_code", 0)
        if biz_code not in (0, None):
            raise ChatError(f"DeepSeek API 錯誤（biz_code={biz_code}）：{data.get('biz_msg', '')}")

    @staticmethod
    def _biz_data(result: dict[str, Any]) -> dict[str, Any]:
        return (result.get("data") or {}).get("biz_data") or {}

    # ── 對話建立 / 刪除 ───────────────────────────────────────
    def create(self) -> str:
        """Create a chat session and return its chat_session_id."""
        result = self._post_json(self.CREATE_SESSION_PATH, {})
        session = self._biz_data(result).get("chat_session") or {}
        chat_id = session.get("id")
        if not isinstance(chat_id, str) or not chat_id:
            raise ChatError("建立對話成功，但回應中沒有 chat_session.id")
        self._active_chat_id = chat_id
        self._parent_message_ids[chat_id] = None
        return chat_id

    def delete(self, chat_id: str | Iterable[str] | None = None) -> bool:
        """Delete one or more chat sessions."""
        selected = chat_id if chat_id is not None else self._active_chat_id
        if selected is None:
            raise ValueError("請提供 chat_id，或先呼叫 create() 建立對話")
        if isinstance(selected, str):
            ids = [selected]
        elif isinstance(selected, Iterable):
            ids = list(selected)
        else:
            raise TypeError("chat_id 必須是字串 ID 或字串 ID 的可迭代物件")
        if not ids or any(not isinstance(item, str) or not item.strip() for item in ids):
            raise ValueError("chat_id 清單不可為空，且每個 ID 都必須是非空字串")

        self._post_json(self.DELETE_SESSION_PATH, {"chat_session_ids": ids})
        for item in ids:
            self._parent_message_ids.pop(item, None)
        if self._active_chat_id in ids:
            self._active_chat_id = None
        return True

    # ── PoW ──────────────────────────────────────────────────
    def _get_pow_header(self, chat_id: str) -> str:
        result = self._post_json(self.POW_PATH, {"target_path": self.COMPLETION_PATH}, chat_id=chat_id)
        challenge = self._biz_data(result).get("challenge")
        if not isinstance(challenge, dict):
            raise ChatError("取得 PoW challenge 失敗：API 沒有回傳 challenge 物件")
        try:
            return make_pow_header(challenge)
        except Exception as exc:  # noqa: BLE001
            raise ChatError(f"計算 PoW challenge 失敗：{exc}") from exc

    # ── 對話（串流） ──────────────────────────────────────────
    def chat_stream(
        self,
        prompt: str,
        chat_id: str | None = None,
        *,
        model_type: str = "default",
        thinking_enabled: bool = False,
        search_enabled: bool = False,
        on_delta: DeltaCallback | None = None,
        on_phase: PhaseCallback | None = None,
    ) -> ChatResult:
        """串流送出 prompt。

        on_phase("pow") 在計算 PoW 前呼叫；on_phase("stream") 在開始串流前呼叫。
        on_delta(kind, piece) 每收到一段文字就呼叫一次。回呼若丟出例外，會中止串流並往外拋出。
        """
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt 必須是非空字串")

        selected_chat_id = chat_id or self._active_chat_id
        if not isinstance(selected_chat_id, str) or not selected_chat_id:
            raise ValueError("請先呼叫 create()，或在 chat_stream() 傳入 chat_id")

        if on_phase:
            on_phase("pow")
        pow_header = self._get_pow_header(selected_chat_id)

        payload = {
            "chat_session_id": selected_chat_id,
            "parent_message_id": self._parent_message_ids.get(selected_chat_id),
            "model_type": model_type,
            "prompt": prompt,
            "ref_file_ids": [],
            "thinking_enabled": bool(thinking_enabled),
            "search_enabled": bool(search_enabled),
            "action": None,
            "preempt": False,
            "shumei_device_id": self.shumei_device_id,
        }
        headers = {
            "Referer": self._referer(selected_chat_id),
            "X-DS-PoW-Response": pow_header,
            "Accept": "text/event-stream",
        }

        if on_phase:
            on_phase("stream")
        try:
            response = self._http.post(
                self.base_url + self.COMPLETION_PATH,
                json=payload,
                headers=headers,
                timeout=self.timeout,
                stream=True,
            )
        except requests.RequestException as exc:
            raise ChatError(f"傳送訊息失敗：{exc}") from exc

        if response.status_code in (401, 403):
            response.close()
            raise AuthenticationError("DeepSeek 拒絕了訊息請求（401/403）。請檢查 DEEPSEEK_COOKIE 或帳號狀態。")

        parser = _StreamParser()
        thinking_chunks: list[str] = []
        answer_chunks: list[str] = []
        error_message: str | None = None
        current_event = ""
        try:
            response.raise_for_status()
            for raw_line in response.iter_lines(decode_unicode=True):
                if not raw_line:
                    continue
                line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else raw_line

                if line.startswith("event:"):
                    current_event = line[6:].strip().lower()
                    continue
                if not line.startswith("data:"):
                    continue

                raw_data = line[5:].strip()
                if raw_data == "[DONE]":
                    break
                log.debug("SSE %s %s", current_event or "-", raw_data[:300])
                try:
                    data = json.loads(raw_data)
                except json.JSONDecodeError:
                    if current_event in {"error", "failed"}:
                        error_message = raw_data
                    continue

                if current_event == "ready" and isinstance(data, dict):
                    new_id = data.get("response_message_id")
                    if isinstance(new_id, int):
                        parser.response_message_id = new_id
                    continue

                if current_event in {"error", "failed"}:
                    error_message = str(data)
                    continue
                if current_event == "hint" and isinstance(data, dict):
                    content = str(data.get("content") or "")
                    reason = str(data.get("finish_reason") or "")
                    if "rate_limit" in reason or "频繁" in content:
                        raise RateLimitError(content or reason)
                    if data.get("type") == "error":
                        error_message = content or reason or str(data)
                    continue
                if isinstance(data, dict) and data.get("code") not in (None, 0):
                    error_message = str(data.get("msg") or data)
                    continue

                if "search" in current_event and isinstance(data, dict):
                    parser.collect_search_event(data)      # 事件名稱含 search 的獨立封包

                for kind, piece in parser.feed(data):
                    if kind == "thinking":
                        thinking_chunks.append(piece)
                    else:
                        answer_chunks.append(piece)
                    if on_delta:
                        on_delta(kind, piece)

            if error_message:
                raise ChatError(f"DeepSeek 對話錯誤：{error_message}")
            if parser.response_message_id is None:
                raise ChatError("對話串流沒有 ready 事件，無法取得 response_message_id")

            answer = "".join(answer_chunks)
            if not answer:
                raise ChatError("DeepSeek 串流結束，但沒有收到文字回覆")
            self._parent_message_ids[selected_chat_id] = parser.response_message_id
            if search_enabled:
                log.debug("本次搜尋到的網頁數：%d", parser.search_count)
            return ChatResult(text=answer, thinking="".join(thinking_chunks), search_count=parser.search_count)
        except requests.RequestException as exc:
            raise ChatError(f"讀取對話串流失敗：{exc}") from exc
        finally:
            response.close()

    def chat(
        self,
        prompt: str,
        chat_id: str | None = None,
        *,
        model_type: str = "default",
        thinking_enabled: bool = False,
        search_enabled: bool = False,
    ) -> str:
        """Send a prompt and return the complete assistant response as text (no streaming callbacks)."""
        return self.chat_stream(
            prompt,
            chat_id,
            model_type=model_type,
            thinking_enabled=thinking_enabled,
            search_enabled=search_enabled,
        ).text