"""Minimal OneBot 11 WebSocket client (NapCat / LLOneBot compatible)."""
from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, Optional

import aiohttp

EventHandler = Callable[[Dict[str, Any]], Awaitable[None]]


class OneBotClient:
    def __init__(self, plugin):
        self.plugin = plugin
        self.on_event: Optional[EventHandler] = None
        self.on_ready: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None
        self._login_task: Optional[asyncio.Task] = None
        self._event_tasks: set = set()
        self.session: Optional[aiohttp.ClientSession] = None
        self.ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self.connected = False
        self.self_id = ""
        self.nickname = ""
        self.last_error = ""
        self.hint = ""
        self.last_event_at = 0.0
        self.connected_at = 0.0
        self.reconnects = 0
        self._pending: Dict[str, asyncio.Future] = {}
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._send_lock = asyncio.Lock()

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="neko_qq_onebot")

    async def stop(self) -> None:
        self._stop.set()
        if self.ws is not None and not self.ws.closed:
            try:
                await self.ws.close()
            except Exception:  # noqa: BLE001
                pass
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        if self.session is not None and not self.session.closed:
            await self.session.close()
        self.session = None
        self.connected = False

    async def restart(self) -> None:
        await self.stop()
        self.start()

    def status(self) -> Dict[str, Any]:
        return {
            "connected": self.connected,
            "self_id": self.self_id,
            "nickname": self.nickname,
            "last_error": self.last_error,
            "hint": self.hint,
            "last_event_at": self.last_event_at,
            "connected_at": self.connected_at,
            "reconnects": self.reconnects,
            "url": self.plugin.cfg.get("bot.onebot_ws", ""),
        }

    # -- connection loop ---------------------------------------------------
    async def _run(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            # SnowLuma 每次重新登录可能换 token；每次重连前都对一次，避免拿着旧 token 死循环。
            sync = getattr(self.plugin, "_sync_snowluma_endpoint", None)
            if callable(sync):
                try:
                    await sync()
                except Exception:  # noqa: BLE001
                    pass
            url = str(self.plugin.cfg.get("bot.onebot_ws", "") or "").strip()
            if not url:
                self.last_error = "未填写 OneBot WebSocket 地址"
                self.hint = "先在「连接与权限」里填写 SnowLuma / NapCat 的 WebSocket 地址"
                await asyncio.sleep(5)
                continue
            if self.session is None or self.session.closed:
                self.session = aiohttp.ClientSession()
            headers = {}
            token = str(self.plugin.cfg.get("bot.token", "") or "").strip()
            if token:
                headers["Authorization"] = f"Bearer {token}"
            try:
                async with self.session.ws_connect(
                    url,
                    headers=headers,
                    heartbeat=30,
                    max_msg_size=0,
                    autoping=True,
                ) as ws:
                    self.ws = ws
                    self.connected = True
                    self.connected_at = time.time()
                    self.last_error = ""
                    self.hint = ""
                    backoff = 2.0
                    await self._on_open()
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await self._handle_text(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {exc}"
                if isinstance(exc, aiohttp.WSServerHandshakeError):
                    self.hint = "token 不匹配（401）：点「重连 OneBot」会自动对齐 SnowLuma 当前 token。"
                elif isinstance(exc, aiohttp.ClientConnectorError):
                    self.hint = "端口拒绝连接：SnowLuma 里的 QQ 已掉线或客户端被关掉了，需要打开 SnowLuma 面板重新登录 QQ。"
                else:
                    self.hint = ""
                if self.plugin.logger:
                    self.plugin.logger.debug("neko_qq: onebot connection error: %s", self.last_error)
            finally:
                self.connected = False
                self.ws = None
                self._fail_pending("连接已断开")
            if self._stop.is_set() or not self.plugin.cfg.get("bot.reconnect", True):
                break
            self.reconnects += 1
            await asyncio.sleep(backoff)
            backoff = min(60.0, backoff * 1.7)

    async def _on_open(self) -> None:
        # Do not block the receive loop on get_login_info: some OneBot
        # implementations never answer it, which used to freeze the socket for
        # 10s after every (re)connect. Configured identity is enough for on_ready.
        self.self_id = str(self.plugin.cfg.get("bot.self_id") or self.plugin.cfg.get("bot.qq") or "")
        self.nickname = str(self.plugin.cfg.get("bot.nickname") or "")
        self._login_task = asyncio.create_task(self._refresh_login_info(), name="neko_qq_login_info")
        if self.on_ready:
            try:
                await self.on_ready({"self_id": self.self_id, "nickname": self.nickname})
            except Exception as exc:  # noqa: BLE001
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: on_ready failed: %s", exc)

    async def _refresh_login_info(self) -> None:
        try:
            info = await self.call("get_login_info", {}, timeout=5)
            data = info.get("data") if isinstance(info, dict) and isinstance(info.get("data"), dict) else info
            if isinstance(data, dict):
                self_id = str(data.get("user_id") or "")
                nickname = str(data.get("nickname") or "")
                if self_id:
                    self.self_id = self_id
                    self.nickname = nickname
                    self.plugin.cfg.set("bot.self_id", self_id)
                    if not int(self.plugin.cfg.get("bot.qq", 0) or 0):
                        self.plugin.cfg.set("bot.qq", int(self_id))
        except Exception as exc:  # noqa: BLE001
            if self.plugin.logger:
                self.plugin.logger.debug("neko_qq: get_login_info unavailable: %s", exc)

    # -- protocol ----------------------------------------------------------
    async def _handle_text(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return
        self.last_event_at = time.time()
        sid = payload.get("self_id")
        if sid and str(sid) != "0":
            if not self.self_id:
                self.self_id = str(sid)
                self.plugin.cfg.set("bot.self_id", self.self_id)
        echo = payload.get("echo")
        if echo and echo in self._pending:
            future = self._pending.pop(echo)
            if not future.done():
                future.set_result(payload)
            return
        if payload.get("post_type"):
            if self.on_event:
                # 不能阻塞 WS 收包循环，否则事件处理里的 send_xxx 等不到 echo 响应。
                task = asyncio.create_task(self._run_event(payload), name="neko_qq_event")
                self._event_tasks.add(task)
                task.add_done_callback(self._event_tasks.discard)

    async def _run_event(self, payload: Dict[str, Any]) -> None:
        try:
            await self.on_event(payload)
        except Exception as exc:  # noqa: BLE001
            if self.plugin.logger:
                self.plugin.logger.exception("neko_qq: event handler failed: %s", exc)

    async def call(self, action: str, params: Optional[Dict[str, Any]] = None, timeout: float = 20.0) -> Dict[str, Any]:
        if not self.connected or self.ws is None or self.ws.closed:
            raise RuntimeError("OneBot 未连接，请确认 NapCat/LLOneBot 已启动")
        echo = uuid.uuid4().hex
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[echo] = future
        payload = {"action": action, "params": params or {}, "echo": echo}
        try:
            async with self._send_lock:
                await self.ws.send_str(json.dumps(payload, ensure_ascii=False))
            result = await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending.pop(echo, None)
        status = str(result.get("status") or "")
        retcode = result.get("retcode", 0)
        if status == "failed" or (retcode not in (0, None, "0")):
            raise RuntimeError(f"{action} 失败: {result.get('message') or result.get('wording') or retcode}")
        return result

    def _fail_pending(self, reason: str) -> None:
        for echo, future in list(self._pending.items()):
            if not future.done():
                future.set_exception(RuntimeError(reason))
            self._pending.pop(echo, None)

    # -- convenience -------------------------------------------------------
    @staticmethod
    def _message_payload(
        text: str,
        reply_to: Any = None,
        quote: bool = True,
        segments=None,
        at_qq: Any = None,
    ) -> Any:
        if segments is not None:
            return segments
        parts = []
        if quote and reply_to:
            parts.append({"type": "reply", "data": {"id": str(reply_to)}})
        if at_qq:
            parts.append({"type": "at", "data": {"qq": str(at_qq)}})
            parts.append({"type": "text", "data": {"text": " "}})
        parts.append({"type": "text", "data": {"text": text or ""}})
        return parts

    async def send_private(self, user_id: Any, text: str, reply_to: Any = None, quote: bool = True) -> Dict[str, Any]:
        payload = self._message_payload(text, reply_to, quote)
        return await self.call("send_private_msg", {"user_id": int(user_id), "message": payload, "auto_escape": False})

    async def send_group(
        self,
        group_id: Any,
        text: str,
        reply_to: Any = None,
        quote: bool = True,
        at_qq: Any = None,
    ) -> Dict[str, Any]:
        payload = self._message_payload(text, reply_to, quote, at_qq=at_qq)
        return await self.call("send_group_msg", {"group_id": int(group_id), "message": payload, "auto_escape": False})

    async def get_msg(self, message_id: Any) -> Dict[str, Any]:
        """Fetch a quoted message so its text/images can be seen."""
        try:
            mid = int(message_id)
        except (TypeError, ValueError):
            return {}
        result = await self.call("get_msg", {"message_id": mid}, timeout=15)
        return result if isinstance(result, dict) else {}

    async def fetch_image_data_url(self, url: str, max_side: int = 768) -> str:
        """Download an image and return a data: URL, optionally downscaled."""
        url = str(url or "").strip()
        if not url:
            return ""
        if url.startswith("data:"):
            return url
        session = self.session
        own_session = False
        if session is None or session.closed:
            session = aiohttp.ClientSession()
            own_session = True
        try:
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status >= 400:
                    return ""
                raw = await resp.read()
                mime = (resp.headers.get("Content-Type") or "image/png").split(";")[0].strip()
        except Exception:  # noqa: BLE001
            return ""
        finally:
            if own_session:
                await session.close()
        if not raw or len(raw) > 12 * 1024 * 1024:
            return ""
        try:
            from io import BytesIO

            from PIL import Image  # type: ignore

            image = Image.open(BytesIO(raw))
            image.thumbnail((max_side, max_side))
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            buf = BytesIO()
            image.save(buf, format="JPEG", quality=84)
            raw = buf.getvalue()
            mime = "image/jpeg"
        except Exception:  # noqa: BLE001
            pass
        return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")

    async def send_image(
        self,
        chat_type: str,
        chat_id: Any,
        image: bytes,
        caption: str = "",
        reply_to: Any = None,
        quote: bool = True,
        at_qq: Any = None,
    ) -> Dict[str, Any]:
        parts = []
        if quote and reply_to:
            parts.append({"type": "reply", "data": {"id": str(reply_to)}})
        if at_qq and chat_type == "group":
            parts.append({"type": "at", "data": {"qq": str(at_qq)}})
            parts.append({"type": "text", "data": {"text": " "}})
        parts.append({"type": "image", "data": {"file": "base64://" + base64.b64encode(image).decode("ascii")}})
        if caption:
            parts.append({"type": "text", "data": {"text": caption}})
        if chat_type == "group":
            return await self.call(
                "send_group_msg",
                {"group_id": int(chat_id), "message": parts, "auto_escape": False},
                timeout=60.0,
            )
        return await self.call(
            "send_private_msg",
            {"user_id": int(chat_id), "message": parts, "auto_escape": False},
            timeout=60.0,
        )

    async def get_cookies(self, domain: str) -> str:
        result = await self.call("get_cookies", {"domain": domain}, timeout=15)
        data = result.get("data") if isinstance(result.get("data"), (dict, str)) else result
        if isinstance(data, dict):
            return str(data.get("cookies") or "")
        return str(data or "")
