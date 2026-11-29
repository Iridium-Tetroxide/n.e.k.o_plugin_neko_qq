"""QQ message pipeline: access control, reply gating, generation and sending."""
from __future__ import annotations

import asyncio
import random
import re
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

from ..core.util import (
    first_line,
    in_quiet_hours,
    looks_like_silence,
    message_preview,
    roll,
    split_bubbles,
    strip_marker,
)
from ..features.affect import extract_favor_delta
from ..features.imagegen import ImageError


class QQBot:
    def __init__(self, plugin):
        self.plugin = plugin
        self._seen: "OrderedDict[str, float]" = OrderedDict()
        self._sent_ids: "OrderedDict[str, Tuple[str, str]]" = OrderedDict()
        self._proactive_task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._simulating = False
        self.last_reply = ""
        self.last_favor_delta: Optional[float] = None
        self.last_error = ""
        self.stats = {"received": 0, "replied": 0, "silent": 0, "dropped": 0, "errors": 0}

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._proactive_task and not self._proactive_task.done():
            return
        self._stop.clear()
        self._proactive_task = asyncio.create_task(self._proactive_loop(), name="neko_qq_proactive")

    async def stop(self) -> None:
        self._stop.set()
        if self._proactive_task:
            self._proactive_task.cancel()
            try:
                await self._proactive_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._proactive_task = None

    # -- event entry -------------------------------------------------------
    async def on_event(self, event: Dict[str, Any]) -> None:
        if event.get("post_type") != "message":
            return
        if event.get("message_type") not in ("private", "group"):
            return
        try:
            await self._handle(event)
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            if self.plugin.logger:
                self.plugin.logger.exception("neko_qq: message handling failed: %s", exc)

    async def simulate(
        self,
        chat_type: str,
        chat_id: str,
        qq: str,
        name: str,
        text: str,
        at_me: bool = False,
    ) -> Dict[str, Any]:
        """Run the reply pipeline against a synthetic OneBot event (no message is sent)."""
        cfg = self.plugin.cfg
        chat_type = chat_type if chat_type in ("private", "group") else "private"
        self_id = str(cfg.get("bot.self_id", "") or cfg.get("bot.qq", "") or "")

        def as_id(value: Any) -> Any:
            try:
                return int(str(value))
            except (TypeError, ValueError):
                return value

        segments: List[Dict[str, Any]] = []
        if at_me:
            segments.append({"type": "at", "data": {"qq": self_id}})
        segments.append({"type": "text", "data": {"text": text}})
        message_id = int(time.time() * 1000)
        event = {
            "post_type": "message",
            "message_type": chat_type,
            "self_id": self_id,
            "user_id": as_id(qq),
            "group_id": as_id(chat_id) if chat_type == "group" else 0,
            "message_id": message_id,
            "message": segments,
            "raw_message": text,
            "sender": {"user_id": as_id(qq), "nickname": name or str(qq), "card": name or str(qq)},
            "time": int(time.time()),
        }
        before = dict(self.stats)
        self.last_reply = ""
        self.last_favor_delta = None
        self._simulating = True
        try:
            await self._handle(event)
        finally:
            self._simulating = False
        delta = {key: self.stats[key] - before.get(key, 0) for key in self.stats}
        return {
            "reply": self.last_reply,
            "would_send": bool(self.last_reply),
            "favor_delta": self.last_favor_delta,
            "stats": delta,
        }

    def _already_seen(self, key: str) -> bool:
        if not key:
            return False
        if key in self._seen:
            return True
        self._seen[key] = time.time()
        while len(self._seen) > 800:
            self._seen.popitem(last=False)
        return False

    def _remember_group(self, group_id: str) -> None:
        seen = self.plugin.sqlite.get_kv("seen_groups", []) or []
        if group_id not in seen:
            seen = (seen + [group_id])[-50:]
            self.plugin.sqlite.set_kv("seen_groups", seen)

    def _remember_sent(self, message_id: Any, chat_type: str, chat_id: Any) -> None:
        if message_id:
            self._sent_ids[str(message_id)] = (chat_type, str(chat_id))
            while len(self._sent_ids) > 500:
                self._sent_ids.popitem(last=False)

    @staticmethod
    def _extract(message: Any, self_id: str) -> Dict[str, Any]:
        """Normalise OneBot array/string messages into text + trigger flags."""
        text_parts: List[str] = []
        at_me = False
        reply_id = ""
        has_image = False
        if isinstance(message, str):
            text_parts.append(message)
        elif isinstance(message, list):
            for seg in message:
                if not isinstance(seg, dict):
                    continue
                kind = seg.get("type")
                data = seg.get("data") or {}
                if kind == "text":
                    text_parts.append(str(data.get("text") or ""))
                elif kind == "at":
                    target = str(data.get("qq") or "")
                    if self_id and target == self_id:
                        at_me = True
                        text_parts.append(" ")
                    else:
                        name = str(data.get("name") or target)
                        text_parts.append(f"@{name} ")
                elif kind == "reply":
                    reply_id = str(data.get("id") or "")
                elif kind == "image":
                    has_image = True
                    text_parts.append("[图片]")
                elif kind in ("face", "mface", "marketface"):
                    text_parts.append("[表情]")
                elif kind == "record":
                    text_parts.append("[语音]")
                elif kind == "video":
                    text_parts.append("[视频]")
                elif kind == "forward":
                    text_parts.append("[聊天记录]")
        text = "".join(text_parts)
        text = re.sub(r"[ \t]+", " ", text).strip()
        if not text and has_image:
            text = "[图片]"
        return {"text": text, "at_me": at_me, "reply_id": reply_id, "self_id": self_id}

    # -- access ------------------------------------------------------------
    def access_allowed(self, chat_type: str, chat_id: Any, qq: Any) -> bool:
        cfg = self.plugin.cfg
        qq_s = str(qq)
        owner = str(cfg.get("access.owner_qq", 0) or 0)
        if owner and qq_s == owner:
            return True
        if chat_type == "private":
            if cfg.get("access.allow_all_private", False):
                return True
            return qq_s in {str(v) for v in cfg.get("access.allow_private", []) or []}
        if cfg.get("access.allow_all_groups", False):
            return True
        return str(chat_id) in {str(v) for v in cfg.get("access.allow_groups", []) or []}

    # -- gate --------------------------------------------------------------
    def _preference_hit(self, text: str) -> Optional[str]:
        lowered = (text or "").lower()
        for word in self.plugin.cfg.get("reply.preference_keywords", []) or []:
            word = str(word).strip()
            if word and word.lower() in lowered:
                return word
        return None

    def _wake_hit(self, text: str) -> bool:
        lowered = (text or "").lower()
        return any(str(w).lower() in lowered for w in (self.plugin.cfg.get("reply.wake_words", []) or []) if str(w).strip())

    # -- main handler ------------------------------------------------------
    async def _handle(self, event: Dict[str, Any]) -> None:
        cfg = self.plugin.cfg
        chat_type = str(event.get("message_type"))
        is_group = chat_type == "group"
        chat_id = event.get("group_id") if is_group else event.get("user_id")
        if chat_id is None:
            return
        qq = str(event.get("user_id") or "")
        self_id = str(event.get("self_id") or self.plugin.onebot.self_id or cfg.get("bot.qq", "") or "")
        if qq and self_id and qq == self_id:
            return
        message_id = event.get("message_id")
        seen_key = f"{chat_type}:{chat_id}:{message_id}" if message_id else ""
        if self._already_seen(seen_key):
            return

        parsed = self._extract(event.get("message", event.get("raw_message", "")), self_id)
        text = parsed["text"]
        if not text:
            return

        sender = event.get("sender") or {}
        name = str(sender.get("card") or sender.get("nickname") or qq)
        self.stats["received"] += 1
        if is_group:
            self._remember_group(str(chat_id))

        if not cfg.get("enabled", True):
            return
        # Email binding codes are handled before the chat allow-list: the code itself
        # proves ownership, and the QQ may not be in the chat whitelist yet.
        if await self._handle_verify_code(chat_type, chat_id, qq, name, text, parsed["at_me"], message_id):
            return
        if not self.access_allowed(chat_type, chat_id, qq):
            self.stats["dropped"] += 1
            return

        if cfg.get("debug.log_messages", True) and self.plugin.logger:
            self.plugin.logger.info(
                "neko_qq: [%s %s] %s: %s",
                chat_type, chat_id, name, message_preview(text, 120),
            )

        # Image command is handled before the reply-probability gate.
        raw_text = text.strip()
        if raw_text.startswith("/生图") or raw_text.startswith("生图 "):
            await self._handle_image(chat_type, chat_id, qq, name, raw_text, message_id)
            return

        # Trigger classification.
        direct = parsed["at_me"] or self._wake_hit(text)
        if parsed["reply_id"]:
            target = self._sent_ids.get(str(parsed["reply_id"]))
            if target and target[1] == str(chat_id):
                direct = True
        pref = self._preference_hit(text)

        if direct and cfg.get("reply.at_always", True):
            decision = "direct"
        elif pref:
            decision = "preference" if roll(cfg.get("reply.preference_chance", 100)) else "skip"
        else:
            decision = "normal" if roll(cfg.get("reply.normal_chance", 100)) else "skip"

        if decision == "skip":
            self.stats["silent"] += 1
            self.plugin.memory.record(chat_type, chat_id, text, qq=qq, name=name, role="user", message_id=message_id)
            self.plugin.mood.observe(text, 0.4)
            return

        history = self.plugin.memory.window(chat_type, chat_id)
        provider = self.plugin.llm.resolve(chat_type, chat_id)
        if not provider:
            self.stats["errors"] += 1
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: no model configured, cannot reply")
            self.plugin.memory.record(chat_type, chat_id, text, qq=qq, name=name, role="user", message_id=message_id)
            return

        system = self.plugin.persona.system_prompt(chat_type, chat_id, qq)
        messages = self.plugin.persona.reply_messages(chat_type, chat_id, qq, name, text, history)
        try:
            answer = await self.plugin.llm.complete(provider, system, messages)
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: model call failed: %s", exc)
            self.plugin.memory.record(chat_type, chat_id, text, qq=qq, name=name, role="user", message_id=message_id)
            return

        marker = str(cfg.get("reply.no_reply_marker", "[…]") or "[…]")
        self.plugin.memory.record(chat_type, chat_id, text, qq=qq, name=name, role="user", message_id=message_id)
        cleaned, favor_delta = extract_favor_delta(answer)
        self.last_favor_delta = favor_delta
        if looks_like_silence(cleaned, marker):
            self.stats["silent"] += 1
            if self.plugin.logger:
                self.plugin.logger.info("neko_qq: model chose silence for %s/%s", chat_type, chat_id)
            self.plugin.mood.observe(text, 0.3)
            return

        cleaned = strip_marker(cleaned, marker)
        bubbles = self._make_bubbles(cleaned)
        if not bubbles:
            self.stats["silent"] += 1
            return
        self.last_reply = "\n".join(bubbles)
        if cfg.get("dry_run", False) or self._simulating:
            if self.plugin.logger:
                self.plugin.logger.info("neko_qq: [dry-run] would reply to %s/%s: %s", chat_type, chat_id, bubbles)
            return

        sent = await self._send_bubbles(chat_type, chat_id, bubbles, reply_to=message_id)
        if not sent:
            return
        self.stats["replied"] += 1
        if favor_delta is not None:
            try:
                report = self.plugin.favor.adjust(qq, favor_delta)
                if self.plugin.logger:
                    self.plugin.logger.info(
                        "neko_qq: favor %s %s -> %s (%s)",
                        qq,
                        report.get("before"),
                        report.get("after"),
                        report.get("reason"),
                    )
            except Exception as exc:  # noqa: BLE001 - favor must never break replies
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: favor update failed: %s", exc)
        self.plugin.mood.observe(text, 0.8)
        self.plugin.memory.wake(chat_type, chat_id)
        for bubble, mid in zip(bubbles, sent):
            self.plugin.memory.record(chat_type, chat_id, bubble, qq="", name=self.plugin.persona.name(), role="assistant", message_id=mid)
            self._remember_sent(mid, chat_type, chat_id)
        self.plugin.memory.maybe_summarize(chat_type, chat_id)

    async def _handle_verify_code(
        self,
        chat_type: str,
        chat_id: Any,
        qq: str,
        name: str,
        text: str,
        at_me: bool,
        message_id: Any,
    ) -> bool:
        """Consume an 8-digit mail-binding code; returns True when this message was consumed."""
        codes = re.findall(r"(?<!\d)(\d{8})(?!\d)", text or "")
        if not codes:
            return False
        for code in codes:
            if not self.plugin.sqlite.mail_binding_by_code(code):
                continue
            if chat_type == "group" and not at_me:
                # 群里不 @ 就不回应，避免把验证码流程暴露给无关群友。
                return True
            result = await self.plugin.mail.verify_code(code, qq)
            if not result:
                return False
            self.plugin.memory.record(chat_type, chat_id, text, qq=qq, name=name, role="user", message_id=message_id)
            await self._send_bubbles(chat_type, chat_id, [result["text"]], reply_to=message_id)
            self.plugin.memory.record(chat_type, chat_id, result["text"], role="assistant")
            self.stats["replied"] += 1
            self.last_reply = result["text"]
            return True
        return False

    async def _handle_image(
        self,
        chat_type: str,
        chat_id: Any,
        qq: str,
        name: str,
        raw_text: str,
        message_id: Any,
    ) -> None:
        """Handle ``/生图 <prompt>`` without consuming a normal reply chance."""
        prompt = raw_text[3:].strip(" \t　:：") if raw_text.startswith("/生图") else raw_text[2:].strip(" \t　:：")
        self.plugin.memory.record(chat_type, chat_id, raw_text, qq=qq, name=name, role="user", message_id=message_id)
        if not prompt:
            await self._send_bubbles(
                chat_type, chat_id, ["用法：/生图 描述你想要的画面，例如 /生图 白龙娘在雨里散步"], reply_to=message_id
            )
            self.stats["replied"] += 1
            return
        cfg = self.plugin.cfg
        if cfg.get("dry_run", False) or self._simulating:
            self.last_reply = "（演练模式不会真的生图）"
            self.stats["replied"] += 1
            return
        try:
            result = await self.plugin.image.generate(prompt, qq=qq)
        except ImageError as exc:
            self.stats["errors"] += 1
            text = f"生图失败：{exc}"
            sent = await self._send_bubbles(chat_type, chat_id, [text], reply_to=message_id)
            if sent:
                self.plugin.memory.record(
                    chat_type, chat_id, text, qq="", name=self.plugin.persona.name(), role="assistant", message_id=sent[0]
                )
            return
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: image generation crashed: %s", exc)
            await self._send_bubbles(chat_type, chat_id, [f"生图失败：{exc}"], reply_to=message_id)
            return
        caption = f"{result['preset']} · 画好啦" if result.get("preset") else "画好啦"
        try:
            resp = await self.plugin.onebot.send_image(
                chat_type, chat_id, result["bytes"], caption=caption, reply_to=message_id
            )
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: image send failed: %s", exc)
            await self._send_bubbles(chat_type, chat_id, ["图生成好了，但发送失败，稍后再试"], reply_to=message_id)
            return
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        mid = data.get("message_id") if isinstance(data, dict) else None
        self.stats["replied"] += 1
        self.last_reply = f"[图片] {result['prompt']}"
        self.plugin.memory.record(
            chat_type,
            chat_id,
            f"[图片] {result['prompt']}",
            qq="",
            name=self.plugin.persona.name(),
            role="assistant",
            message_id=mid,
        )
        if mid:
            self._remember_sent(mid, chat_type, chat_id)
        self.plugin.mood.observe(raw_text, 0.6)

    def _make_bubbles(self, text: str) -> List[str]:
        cfg = self.plugin.cfg
        max_chars = int(cfg.get("reply.max_chars", 400) or 400)
        if not cfg.get("reply.split_replies", True):
            cleaned = (text or "").strip()
            if max_chars > 0 and len(cleaned) > max_chars:
                cleaned = cleaned[:max_chars].rstrip()
            return [cleaned] if cleaned else []
        return split_bubbles(
            text,
            max_bubbles=int(cfg.get("reply.max_bubbles", 3) or 3),
            max_chars=max_chars,
        )

    async def _send_bubbles(
        self,
        chat_type: str,
        chat_id: Any,
        bubbles: List[str],
        *,
        reply_to: Any = None,
        quote: Optional[bool] = None,
    ) -> List[str]:
        cfg = self.plugin.cfg
        if quote is None:
            quote = bool(cfg.get("reply.quote", True))
        try:
            tmin = float(cfg.get("reply.typing_min", 0.4) or 0)
            tmax = float(cfg.get("reply.typing_max", 1.6) or 0)
        except (TypeError, ValueError):
            tmin, tmax = 0.4, 1.6
        sent_ids: List[str] = []
        for index, bubble in enumerate(bubbles):
            if index:
                await asyncio.sleep(min(1.2, max(0.2, random.uniform(0.2, 0.6))))
            else:
                delay = random.uniform(max(0.0, tmin), max(tmin, tmax))
                if delay > 0:
                    await asyncio.sleep(min(delay, 3.0))
            try:
                if chat_type == "group":
                    result = await self.plugin.onebot.send_group(chat_id, bubble, reply_to=reply_to if index == 0 else None, quote=quote)
                else:
                    result = await self.plugin.onebot.send_private(chat_id, bubble, reply_to=reply_to if index == 0 else None, quote=quote)
                data = result.get("data") if isinstance(result.get("data"), dict) else {}
                message_id = data.get("message_id")
                if message_id is not None:
                    sent_ids.append(str(message_id))
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: send failed: %s", exc)
                break
        return sent_ids

    # -- public helpers ----------------------------------------------------
    async def send_text(self, chat_type: str, chat_id: Any, text: str, reply_to: Any = None) -> bool:
        if not (text or "").strip():
            return False
        if self.plugin.cfg.get("dry_run", False):
            if self.plugin.logger:
                self.plugin.logger.info("neko_qq: [dry-run] %s/%s <- %s", chat_type, chat_id, text)
            return False
        sent = await self._send_bubbles(chat_type, chat_id, [text], reply_to=reply_to)
        if sent:
            self.plugin.memory.record(chat_type, chat_id, text, qq="", name=self.plugin.persona.name(), role="assistant", message_id=sent[0])
            self._remember_sent(sent[0], chat_type, chat_id)
        return bool(sent)

    async def notify_owner(self, text: str) -> bool:
        owner = str(self.plugin.cfg.get("access.owner_qq", 0) or 0)
        if not owner:
            return False
        try:
            return await self.send_text("private", owner, text)
        except Exception as exc:  # noqa: BLE001
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: notify owner failed: %s", exc)
            return False

    # -- proactive ---------------------------------------------------------
    async def _proactive_loop(self) -> None:
        await asyncio.sleep(20)
        while not self._stop.is_set():
            try:
                await self.proactive_tick()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: proactive tick failed: %s", exc)
            await asyncio.sleep(90)

    def _known_groups(self) -> List[str]:
        groups = {str(g) for g in self.plugin.cfg.get("access.allow_groups", []) or []}
        groups.update(str(g) for g in (self.plugin.cfg.get("proactive.groups", {}) or {}).keys())
        seen = self.plugin.sqlite.get_kv("seen_groups", []) or []
        groups.update(str(g) for g in seen)
        return [g for g in groups if g and g != "0"]

    def _group_policy(self, group_id: str) -> Dict[str, Any]:
        cfg = self.plugin.cfg
        base = {
            "enabled": True,
            "max_per_hour": int(cfg.get("proactive.default_max_per_hour", 2) or 0),
            "max_per_day": int(cfg.get("proactive.default_max_per_day", 6) or 0),
            "min_interval_min": int(cfg.get("proactive.min_interval_min", 30) or 0),
            "chance": float(cfg.get("proactive.chance", 30) or 0),
        }
        override = (cfg.get("proactive.groups", {}) or {}).get(group_id, {})
        if isinstance(override, dict):
            for key in base:
                if key in override and override[key] not in (None, ""):
                    try:
                        base[key] = int(override[key]) if key != "chance" else float(override[key])
                    except (TypeError, ValueError):
                        pass
        return base

    async def proactive_tick(self) -> None:
        cfg = self.plugin.cfg
        if not cfg.get("proactive.enabled", False) or cfg.get("dry_run", False):
            return
        if not self.plugin.onebot.connected:
            return
        if in_quiet_hours(cfg.get("proactive.quiet_start", 1), cfg.get("proactive.quiet_end", 8)):
            return
        idle_min = int(cfg.get("proactive.idle_minutes", 45) or 0)
        now = time.time()
        allow_all = bool(cfg.get("access.allow_all_groups", False))
        allowed = {str(g) for g in cfg.get("access.allow_groups", []) or []}
        for group_id in self._known_groups():
            if not allow_all and group_id not in allowed:
                continue
            policy = self._group_policy(group_id)
            if not policy.get("enabled", True):
                continue
            last = self.plugin.sqlite.last_proactive(group_id)
            gap = int(policy.get("min_interval_min", 0) or 0) * 60
            if last and now - float(last.get("ts") or 0) < gap:
                continue
            max_hour = int(policy.get("max_per_hour", 0) or 0)
            max_day = int(policy.get("max_per_day", 0) or 0)
            if max_hour > 0 and self.plugin.sqlite.count_proactive(group_id, 3600) >= max_hour:
                continue
            if max_day > 0 and self.plugin.sqlite.count_proactive(group_id, 86400) >= max_day:
                continue
            recent = self.plugin.sqlite.recent_messages("group", group_id, 1)
            if not recent:
                continue
            try:
                last_ts = float(recent[-1].get("ts") or 0)
            except (TypeError, ValueError):
                last_ts = 0
            # Interjecting only makes sense while the group is actually talking:
            # activity within 30 minutes, and the bot itself quiet for idle_minutes.
            if now - last_ts > 30 * 60:
                continue
            last_bot = self.plugin.sqlite.last_bot_message("group", group_id)
            if idle_min and last_bot and now - float(last_bot.get("ts") or 0) < idle_min * 60:
                continue
            chance = float(policy.get("chance", 0) or 0) * self.plugin.mood.chatty()
            if not roll(chance):
                continue
            await self._proactive_say(group_id)

    async def _proactive_say(self, group_id: str) -> None:
        provider = self.plugin.llm.resolve("group", group_id)
        if not provider:
            return
        history = self.plugin.memory.window("group", group_id)
        system = self.plugin.persona.system_prompt("group", group_id, "")
        messages = self.plugin.persona.proactive_prompt(group_id, history)
        try:
            answer = await self.plugin.llm.complete(provider, system, messages, temperature=0.9)
        except Exception as exc:  # noqa: BLE001
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: proactive generation failed: %s", exc)
            return
        marker = str(self.plugin.cfg.get("reply.no_reply_marker", "[…]") or "[…]")
        cleaned, _favor_delta = extract_favor_delta(answer)
        if looks_like_silence(cleaned, marker):
            return
        bubbles = self._make_bubbles(strip_marker(cleaned, marker))
        if not bubbles:
            return
        sent = await self._send_bubbles("group", group_id, bubbles)
        if sent:
            self.plugin.sqlite.log_proactive(group_id)
            self.plugin.memory.wake("group", group_id)
            for bubble, mid in zip(bubbles, sent):
                self.plugin.memory.record("group", group_id, bubble, qq="", name=self.plugin.persona.name(), role="assistant", message_id=mid)
                self._remember_sent(mid, "group", group_id)
            if self.plugin.logger:
                self.plugin.logger.info("neko_qq: proactive message to group %s: %s", group_id, first_line(bubbles[0]))

    # -- stats -------------------------------------------------------------
    def status(self) -> Dict[str, Any]:
        data = dict(self.stats)
        data["last_error"] = self.last_error
        return data
