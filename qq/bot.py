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
from ..features.behavior import extract_blacklist, sanitize_control_tags
from ..features.dependency import extract_dependency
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
        self.last_dependency_delta: Optional[float] = None
        self.last_error = ""
        self.last_behavior_review: Optional[Dict[str, Any]] = None
        self.last_sleep_reminder = ""
        self.stats = {"received": 0, "replied": 0, "silent": 0, "dropped": 0, "blocked": 0, "errors": 0}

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
        reply_id: str = "",
        images: Optional[List[str]] = None,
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
        if reply_id:
            segments.append({"type": "reply", "data": {"id": str(reply_id)}})
        if at_me:
            segments.append({"type": "at", "data": {"qq": self_id}})
        for url in images or []:
            if url:
                segments.append({"type": "image", "data": {"url": str(url), "file": str(url)}})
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
        self.last_dependency_delta = None
        self.last_sleep_reminder = ""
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
            "sleep_reminder": self.last_sleep_reminder,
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
        images: List[str] = []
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
                    src = str(data.get("url") or data.get("file") or "")
                    if src and src not in images and not src.startswith("base64://"):
                        images.append(src)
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
        return {"text": text, "at_me": at_me, "reply_id": reply_id, "self_id": self_id, "images": images}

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

    @staticmethod
    def _wants_image(text: str) -> bool:
        """True when the message seems to refer to an image already in the chat."""
        return bool(
            re.search(
                r"(图片|照片|截图|画面|看图|看看这|看看上|上面那张|上面这张|刚才那张|刚才这张|"
                r"这张图|那张图|图里|图中|这几张|那几张|表情包|表情|画的|绘)",
                str(text or ""),
            )
        )

    def _normal_chance(self, cfg: Dict[str, Any], chat_type: str) -> float:
        """Per-chat-type ordinary-message reply chance (-1 falls back to the legacy global)."""
        key = "reply.group_chance" if chat_type == "group" else "reply.private_chance"
        value = cfg.get(key)
        try:
            value = float(value)
        except (TypeError, ValueError):
            value = -1.0
        if value < 0:
            try:
                return float(cfg.get("reply.normal_chance", 100))
            except (TypeError, ValueError):
                return 100.0
        return value

    # -- main handler ------------------------------------------------------
    async def _quoted_context(self, reply_id: Any) -> Tuple[str, List[str]]:
        """Return the text/images of the message this event quotes."""
        if not reply_id:
            return "", []
        try:
            data = await self.plugin.onebot.get_msg(reply_id)
        except Exception:  # noqa: BLE001
            return "", []
        payload = data.get("data") if isinstance(data, dict) else None
        message: Any = ""
        if isinstance(payload, dict):
            message = payload.get("message") or payload.get("raw_message") or ""
        elif isinstance(payload, list):
            message = payload
        if not message:
            return "", []
        parsed = self._extract(message, str(self.plugin.onebot.self_id or ""))
        text = str(parsed.get("text") or "").strip()
        if len(text) > 300:
            text = text[:300] + "…"
        return text, list(parsed.get("images") or [])

    @staticmethod
    def _attach_images(
        messages: List[Dict[str, Any]], data_urls: List[str], hint: str = ""
    ) -> List[Dict[str, Any]]:
        if not data_urls or not messages:
            return messages
        for message in reversed(messages):
            if message.get("role") != "user":
                continue
            parts: List[Dict[str, Any]] = [{"type": "text", "text": str(message.get("content") or "")}]
            for url in data_urls:
                parts.append({"type": "image_url", "image_url": {"url": url}})
            if hint:
                parts.append({"type": "text", "text": hint})
            message["content"] = parts
            break
        return messages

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
        quoted_text, quoted_images = "", []
        if parsed.get("reply_id"):
            quoted_text, quoted_images = await self._quoted_context(parsed["reply_id"])
        images: List[str] = []
        for src in list(quoted_images) + list(parsed.get("images") or []):
            if src and src not in images:
                images.append(src)
        images = images[:2]
        if not images and self._wants_image(text):
            # "看看上面那张图" refers to an image that is no longer the current message:
            # reuse the newest image URLs cached with chat history.
            images = self.plugin.sqlite.recent_media(chat_type, chat_id, 30)[:2]
        if not text and not quoted_text and not images:
            return
        gate_text = sanitize_control_tags(text or ("[图片]" if images else ""))
        model_text = sanitize_control_tags(text)
        if quoted_text:
            model_text = sanitize_control_tags(f"[引用] {quoted_text}\n{text}".strip())
        if images and not model_text:
            model_text = "[对方发来了一张图片]"

        sender = event.get("sender") or {}
        name = str(sender.get("card") or sender.get("nickname") or qq)
        self.stats["received"] += 1
        if is_group:
            self._remember_group(str(chat_id))

        if not cfg.get("enabled", True):
            return
        try:
            self.plugin.behavior.remember_name(qq, name)
        except Exception:  # noqa: BLE001 - naming is cosmetic
            pass
        if self.plugin.behavior.is_blocked(qq):
            # 小黑屋：这个账号的消息在进入模型之前就被丢弃。
            self.stats["blocked"] += 1
            if self.plugin.logger:
                self.plugin.logger.info("neko_qq: blocked message from %s (%s) in %s %s", name, qq, chat_type, chat_id)
            return
        # Email binding codes are handled before the chat allow-list: the code itself
        # proves ownership, and the QQ may not be in the chat whitelist yet.
        if await self._handle_verify_code(chat_type, chat_id, qq, name, gate_text, parsed["at_me"], message_id):
            return
        if not self.access_allowed(chat_type, chat_id, qq):
            self.stats["dropped"] += 1
            return
        try:
            # Only accounts that got through blacklist/allow-list are registered,
            # so blocked or unrelated group members never pollute the mainline pool.
            await self.plugin.trust.activate(qq, name)
        except Exception:  # noqa: BLE001 - trust activation must never block messaging
            pass

        # 情感依赖倾向：确定性识别，只在会进入模型的私聊/@/引用回复里计入，
        # 普通群聊消息不涨依赖度。
        quoted_bot = False
        if parsed.get("reply_id"):
            quoted = self._sent_ids.get(str(parsed["reply_id"]))
            quoted_bot = bool(quoted and str(quoted[1]) == str(chat_id))
        addressed = chat_type == "private" or bool(parsed.get("at_me")) or quoted_bot
        if addressed and self.plugin.behavior.emotional_guard_enabled():
            try:
                recent_text = " ".join(
                    str(item.get("text") or "")
                    for item in self.plugin.sqlite.recent_messages(chat_type, chat_id, 8)
                )
                emotional_hit, emotional_delta = self.plugin.behavior.emotional_match(
                    gate_text, recent_text
                )
                if emotional_hit:
                    await self.plugin.dependency.add_direct(
                        qq,
                        emotional_delta,
                        f"情感依赖倾向：{emotional_hit}",
                        name,
                        chat_type,
                        chat_id,
                    )
                    if self.plugin.behavior.should_remind_emotional(qq):
                        reminder = self.plugin.behavior.emotional_reminder_text()
                        await self.plugin.onebot.send_private(qq, reminder)
                        self.plugin.behavior.mark_emotional_reminded(qq)
            except Exception as exc:  # noqa: BLE001 - guard must never break replies
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: emotional guard failed: %s", exc)

        try:
            await self.plugin.report.observe(chat_type, chat_id, qq, name, gate_text, message_id=message_id)
        except Exception as exc:  # noqa: BLE001
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: report observe failed: %s", exc)

        if chat_type == "private" and qq:
            try:
                await self.plugin.sleep.maybe_remind(qq)
            except Exception as exc:  # noqa: BLE001 - never break replies
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: sleep guard failed: %s", exc)

        if cfg.get("debug.log_messages", True) and self.plugin.logger:
            self.plugin.logger.info(
                "neko_qq: [%s %s] %s: %s",
                chat_type, chat_id, name, message_preview(gate_text, 120),
            )

        # Image command is handled before the reply-probability gate.
        raw_text = gate_text.strip()
        if raw_text.startswith("/生图") or raw_text.startswith("生图 "):
            await self._handle_image(chat_type, chat_id, qq, name, raw_text, message_id)
            return

        # Trigger classification.
        direct = addressed or self._wake_hit(gate_text)
        pref = self._preference_hit(gate_text)

        if direct and cfg.get("reply.at_always", True):
            decision = "direct"
        elif pref:
            decision = "preference" if roll(cfg.get("reply.preference_chance", 100)) else "skip"
        else:
            decision = "normal" if roll(self._normal_chance(cfg, chat_type)) else "skip"

        if decision == "skip":
            self.stats["silent"] += 1
            self.plugin.memory.record(chat_type, chat_id, model_text, qq=qq, name=name, role="user", message_id=message_id, media=images)
            self._observe_mood(gate_text, 0.4, chat_type, qq)
            return

        allowed, quota_reason = self.plugin.reply_quota.allowed()
        if not allowed:
            self.stats["silent"] += 1
            if self.plugin.logger:
                self.plugin.logger.info("neko_qq: reply quota exhausted for %s/%s: %s", chat_type, chat_id, quota_reason)
            self.plugin.memory.record(chat_type, chat_id, model_text, qq=qq, name=name, role="user", message_id=message_id, media=images)
            return

        self._dependency_allowed = addressed
        self._affection_allowed = addressed
        history = self.plugin.memory.window(chat_type, chat_id)
        provider = self.plugin.llm.resolve(chat_type, chat_id)
        if not provider:
            self.stats["errors"] += 1
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: no model configured, cannot reply")
            self.plugin.memory.record(chat_type, chat_id, model_text, qq=qq, name=name, role="user", message_id=message_id, media=images)
            return

        trust = await self.plugin.trust.get(qq) if qq else None
        system = self.plugin.persona.system_prompt(chat_type, chat_id, qq, trust)
        messages = self.plugin.persona.reply_messages(chat_type, chat_id, qq, name, model_text, history)
        data_urls: List[str] = []
        if images and cfg.get("reply.see_images", True) and provider.get(
            "vision", provider.get("type") != "host"
        ):
            for src in images:
                data_url = await self.plugin.onebot.fetch_image_data_url(src)
                if data_url:
                    data_urls.append(data_url)
            if data_urls:
                try:
                    hint = self.plugin.image.catalog_hint()
                except Exception:  # noqa: BLE001
                    hint = ""
                self._attach_images(messages, data_urls, hint)
        try:
            answer = await self.plugin.llm.complete(provider, system, messages)
        except Exception as exc:  # noqa: BLE001
            if data_urls:
                # Vision may be unsupported by the chosen model; retry text-only.
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: vision call failed, retry text-only: %s", exc)
                messages = self.plugin.persona.reply_messages(chat_type, chat_id, qq, name, model_text, history)
                try:
                    answer = await self.plugin.llm.complete(provider, system, messages)
                except Exception as exc2:  # noqa: BLE001
                    self.stats["errors"] += 1
                    if self.plugin.logger:
                        self.plugin.logger.warning("neko_qq: model call failed: %s", exc2)
                    self.plugin.memory.record(chat_type, chat_id, model_text, qq=qq, name=name, role="user", message_id=message_id, media=images)
                    return
            else:
                self.stats["errors"] += 1
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: model call failed: %s", exc)
                self.plugin.memory.record(chat_type, chat_id, model_text, qq=qq, name=name, role="user", message_id=message_id, media=images)
                return

        marker = str(cfg.get("reply.no_reply_marker", "[…]") or "[…]")
        self.plugin.memory.record(chat_type, chat_id, model_text, qq=qq, name=name, role="user", message_id=message_id, media=images)
        cleaned, favor_delta = extract_favor_delta(answer)
        cleaned, dependency_delta, dependency_reason = extract_dependency(cleaned)
        cleaned, blacklist_reason = extract_blacklist(cleaned)
        if not getattr(self, "_affection_allowed", False) and favor_delta is not None and favor_delta > 0:
            favor_delta = None
        self.last_favor_delta = favor_delta
        self.last_dependency_delta = dependency_delta
        if looks_like_silence(cleaned, marker):
            self.stats["silent"] += 1
            if blacklist_reason:
                try:
                    self.plugin.behavior.add_strike(qq, blacklist_reason, by="model", name=name)
                except Exception as exc:  # noqa: BLE001 - blacklist must never break replies
                    if self.plugin.logger:
                        self.plugin.logger.warning("neko_qq: blacklist update failed: %s", exc)
            if self.plugin.logger:
                self.plugin.logger.info("neko_qq: model chose silence for %s/%s", chat_type, chat_id)
            self._observe_mood(text, 0.3, chat_type, qq)
            return

        cleaned = strip_marker(cleaned, marker)
        if not getattr(self, "_affection_allowed", False) and favor_delta is not None and favor_delta > 0:
            favor_delta = None
        cleaned, favor_delta, dependency_delta, dependency_reason, blacklist_reason = await self._review_and_rewrite(
            cleaned,
            provider,
            system,
            marker,
            favor_delta,
            dependency_delta,
            dependency_reason,
            blacklist_reason,
        )
        if not getattr(self, "_affection_allowed", False):
            favor_delta = None
        self.last_favor_delta = favor_delta
        if not cleaned:
            self.stats["silent"] += 1
            return
        bubbles = self._make_bubbles(cleaned)
        if not bubbles:
            self.stats["silent"] += 1
            return
        self.last_reply = "\n".join(bubbles)
        if cfg.get("dry_run", False) or self._simulating:
            if self.plugin.logger:
                self.plugin.logger.info("neko_qq: [dry-run] would reply to %s/%s: %s", chat_type, chat_id, bubbles)
            return

        sent = await self._send_bubbles(
            chat_type,
            chat_id,
            bubbles,
            reply_to=message_id,
            at_qq=qq if cfg.get("reply.at_sender", True) else None,
        )
        if not sent:
            return
        self.stats["replied"] += 1
        try:
            self.plugin.favor.touch(qq)
        except Exception:  # noqa: BLE001 - favor bookkeeping must never break replies
            pass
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
        if dependency_delta is not None and (
            getattr(self, "_dependency_allowed", False) or dependency_delta < 0
        ):
            try:
                dep = await self.plugin.dependency.observe(
                    qq,
                    name,
                    dependency_delta,
                    dependency_reason,
                    chat_type,
                    chat_id,
                )
                self.plugin.dependency.clear_pending(qq)
                if self.plugin.logger:
                    self.plugin.logger.info(
                        "neko_qq: dependency %s %s -> %s (%s)",
                        qq,
                        dep.get("before"),
                        dep.get("after"),
                        dep.get("reason"),
                    )
            except Exception as exc:  # noqa: BLE001 - dependency must never break replies
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: dependency update failed: %s", exc)
        if blacklist_reason:
            try:
                strike = self.plugin.behavior.add_strike(qq, blacklist_reason, by="model", name=name)
                if self.plugin.logger:
                    self.plugin.logger.info(
                        "neko_qq: blacklist strike %s -> %s/%s (%s)",
                        qq,
                        strike.get("count"),
                        strike.get("threshold"),
                        blacklist_reason,
                    )
            except Exception as exc:  # noqa: BLE001 - blacklist must never break replies
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: blacklist update failed: %s", exc)
        self._observe_mood(text, 0.8, chat_type, qq)
        self.plugin.memory.wake(chat_type, chat_id)
        for bubble, mid in zip(bubbles, sent):
            self.plugin.memory.record(chat_type, chat_id, bubble, qq="", name=self.plugin.persona.name(), role="assistant", message_id=mid)
            self._remember_sent(mid, chat_type, chat_id)
        self.plugin.memory.maybe_summarize(chat_type, chat_id)

    async def _review_and_rewrite(
        self,
        text: str,
        provider: Dict[str, Any],
        system: str,
        marker: str,
        favor_delta: Optional[float],
        dependency_delta: Optional[float],
        dependency_reason: str,
        blacklist_reason: str,
    ) -> Tuple[str, Optional[float], Optional[float], str, str]:
        """Check the draft against 发送前 rules and rewrite it when it fails."""
        behavior = self.plugin.behavior
        if not text.strip() or not behavior.review_enabled():
            return text, favor_delta, dependency_delta, dependency_reason, blacklist_reason
        hard_rules = [rule for rule in behavior.rules_by_scope("send") if rule["level"] in ("must", "never")]
        if not hard_rules:
            return text, favor_delta, dependency_delta, dependency_reason, blacklist_reason

        attempts = behavior.max_rewrites()
        for attempt in range(attempts + 1):
            review = await behavior.review(text, provider)
            self.last_behavior_review = review
            if review.get("ok"):
                return text, favor_delta, dependency_delta, dependency_reason, blacklist_reason
            if attempt >= attempts:
                break
            if self.plugin.logger:
                self.plugin.logger.info(
                    "neko_qq: behavior review rejected draft (%s), rewriting attempt %s/%s",
                    review.get("violations") or review.get("error"),
                    attempt + 1,
                    attempts,
                )
            try:
                rewritten = await self.plugin.llm.complete(
                    provider,
                    system,
                    [{"role": "user", "content": behavior.rewrite_instruction(text, review)}],
                )
            except Exception as exc:  # noqa: BLE001 - try the next attempt / fallback
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: behavior rewrite failed: %s", exc)
                continue
            rewritten_clean, new_favor = extract_favor_delta(rewritten)
            rewritten_clean, new_dep, new_dep_reason = extract_dependency(rewritten_clean)
            rewritten_clean, new_blacklist = extract_blacklist(rewritten_clean)
            if new_favor is not None:
                favor_delta = new_favor
            if new_dep is not None:
                dependency_delta = new_dep
                dependency_reason = new_dep_reason
            if new_blacklist:
                blacklist_reason = new_blacklist
            rewritten_clean = strip_marker(rewritten_clean, marker).strip()
            if not rewritten_clean:
                break
            text = rewritten_clean

        fallback = behavior.fallback_reply()
        if self.plugin.logger:
            self.plugin.logger.info("neko_qq: behavior review still failing, using %s", "fallback reply" if fallback else "silence")
        return (fallback if fallback else ""), favor_delta, dependency_delta, dependency_reason, blacklist_reason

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
            await self._send_bubbles(
                chat_type,
                chat_id,
                [result["text"]],
                reply_to=message_id,
                at_qq=qq if self.plugin.cfg.get("reply.at_sender", True) else None,
            )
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
        if not self.plugin.image.allowed(chat_type, chat_id, qq):
            self.stats["dropped"] += 1
            if self.plugin.logger:
                self.plugin.logger.info("neko_qq: image access denied for %s:%s qq=%s", chat_type, chat_id, qq)
            return
        if not prompt:
            await self._send_bubbles(
                chat_type,
                chat_id,
                ["用法：/生图 描述你想要的画面，例如 /生图 白龙娘在雨里散步"],
                reply_to=message_id,
                at_qq=qq if self.plugin.cfg.get("reply.at_sender", True) else None,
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
            sent = await self._send_bubbles(
                chat_type,
                chat_id,
                [text],
                reply_to=message_id,
                at_qq=qq if self.plugin.cfg.get("reply.at_sender", True) else None,
            )
            if sent:
                self.plugin.memory.record(
                    chat_type, chat_id, text, qq="", name=self.plugin.persona.name(), role="assistant", message_id=sent[0]
                )
            return
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: image generation crashed: %s", exc)
            await self._send_bubbles(
                chat_type,
                chat_id,
                [f"生图失败：{exc}"],
                reply_to=message_id,
                at_qq=qq if self.plugin.cfg.get("reply.at_sender", True) else None,
            )
            return
        caption = f"{result['preset']} · 画好啦" if result.get("preset") else "画好啦"
        try:
            resp = await self.plugin.onebot.send_image(
                chat_type,
                chat_id,
                result["bytes"],
                caption=caption,
                reply_to=message_id,
                at_qq=qq if self.plugin.cfg.get("reply.at_sender", True) else None,
            )
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: image send failed: %s", exc)
            await self._send_bubbles(
                chat_type,
                chat_id,
                ["图生成好了，但发送失败，稍后再试"],
                reply_to=message_id,
                at_qq=qq if self.plugin.cfg.get("reply.at_sender", True) else None,
            )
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
        self._observe_mood(raw_text, 0.6, chat_type, qq)

    def _observe_mood(self, text: str, weight: float, chat_type: str, qq: str) -> None:
        try:
            owner = False
            if chat_type == "group":
                try:
                    owner = self.plugin.trust.is_owner(qq)
                except Exception:  # noqa: BLE001
                    owner = False
            if chat_type == "group" and not owner:
                self.plugin.mood.observe_group(text, weight)
            else:
                self.plugin.mood.observe(text, weight)
        except Exception as exc:  # noqa: BLE001 - mood must never break replies
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: mood update failed: %s", exc)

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
        at_qq: Any = None,
        count_quota: bool = True,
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
                    result = await self.plugin.onebot.send_group(
                        chat_id,
                        bubble,
                        reply_to=reply_to if index == 0 else None,
                        quote=quote,
                        at_qq=at_qq if index == 0 else None,
                    )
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
        if sent_ids and count_quota:
            self.plugin.reply_quota.record(chat_type, chat_id)
        return sent_ids

    # -- public helpers ----------------------------------------------------
    async def send_text(self, chat_type: str, chat_id: Any, text: str, reply_to: Any = None) -> bool:
        if not (text or "").strip():
            return False
        if self.plugin.cfg.get("dry_run", False):
            if self.plugin.logger:
                self.plugin.logger.info("neko_qq: [dry-run] %s/%s <- %s", chat_type, chat_id, text)
            return False
        sent = await self._send_bubbles(chat_type, chat_id, [text], reply_to=reply_to, count_quota=False)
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
        allowed, _reason = self.plugin.reply_quota.allowed()
        if not allowed:
            return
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
        sent = await self._send_bubbles("group", group_id, bubbles, count_quota=False)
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
