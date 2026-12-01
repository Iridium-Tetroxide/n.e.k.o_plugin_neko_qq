"""Keyword-triggered digests for the owner ("汇报").

The bot watches chats it is allowed in.  When a message hits one of the
configured keywords it waits ``report.delay_sec`` seconds; another hit in the
same chat restarts the wait and keeps the original start time, so everything
from the first hit through the last hit (inclusive) is summarised together and
sent to the owner by QQ private message, e-mail, both, or a channel chosen by
the model.  Messages arriving after the last hit while the timer is running are
not part of that window.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

from ..core.util import fmt_ts, strip_favor_tags

REPORT_SYSTEM = (
    "你是 QQ 聊天汇报助手。根据给你的聊天记录，整理与关键词相关的内容，写给主人看的汇报。\n"
    "要求：中文；先给一句总览，再用 2-6 条要点列出谁说了什么、有什么结论或待办；"
    "只写记录里真实出现的内容，不要编造，不要提自己是 AI 或插件，不要输出任何 XML/HTML 标签；"
    "总长度不超过 500 字。"
)

CHANNEL_SYSTEM = (
    "你要决定一条汇报用哪种方式发给主人。只回复一个词：private（QQ 私聊）或 email（邮件）。"
    "内容偏长、偏正式、需要留档时选 email；偏短、偏即时提醒时选 private。不要解释。"
)


class ReportService:
    def __init__(self, plugin) -> None:
        self.plugin = plugin
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._closed = False

    # -- helpers -----------------------------------------------------------
    def _cfg(self, key: str, default: Any = None) -> Any:
        return self.plugin.cfg.get(key, default)

    def _chat_label(self, chat_type: str, chat_id: Any) -> str:
        if chat_type == "group":
            return f"群 {chat_id}"
        return f"私聊 {chat_id}"

    def _keyword_hit(self, text: str) -> Optional[str]:
        text = (text or "").lower()
        if not text:
            return None
        for word in self.plugin.cfg.string_list("report.keywords"):
            needle = word.strip().lower()
            if needle and needle in text:
                return word
        return None

    def _owner(self) -> str:
        return str(self.plugin.cfg.get("access.owner_qq", "") or "").strip()

    def _email_target(self) -> str:
        configured = str(self.plugin.cfg.get("report.email", "") or "").strip()
        if configured:
            return configured
        owner = self._owner()
        if owner:
            try:
                row = self.plugin.sqlite.mail_binding_by_qq(owner)
                if row and row.get("email"):
                    return str(row["email"])
            except Exception:  # noqa: BLE001
                pass
        return ""

    def status(self) -> Dict[str, Any]:
        cfg = self.plugin.cfg
        last = self.plugin.sqlite.get_kv("report:last", {}) or {}
        mail_ready = bool(self.plugin.mail.configured())
        return {
            "enabled": bool(cfg.get("report.enabled", False)),
            "keywords": cfg.string_list("report.keywords"),
            "groups": cfg.string_list("report.groups"),
            "privates": cfg.string_list("report.privates"),
            "delay_sec": int(cfg.get("report.delay_sec", 300) or 300),
            "channel": str(cfg.get("report.channel", "private") or "private"),
            "email": self._email_target(),
            "email_configured": bool(self._email_target()),
            "mail_ready": mail_ready,
            "mail_error": "" if mail_ready else "邮箱未配置或缺少 SMTP 授权码",
            "owner": self._owner(),
            "pending": len(self._pending),
            "last": last,
        }

    # -- triggers ----------------------------------------------------------
    async def observe(
        self,
        chat_type: str,
        chat_id: Any,
        qq: str,
        name: str,
        text: str,
        message_id: Any = None,
    ) -> None:
        if self._closed or not self.plugin.cfg.get("report.enabled", False):
            return
        watch_path = "report.groups" if chat_type == "group" else "report.privates"
        watched = {str(item).strip() for item in self.plugin.cfg.string_list(watch_path) if str(item).strip()}
        if watched and str(chat_id) not in watched:
            return
        hit = self._keyword_hit(text)
        if not hit:
            return
        key = f"{chat_type}:{chat_id}"
        now = time.time()
        session = self._pending.get(key)
        if session:
            session["last_ts"] = now
            session["last_id"] = message_id
            session["hits"] += 1
            old = session.get("task")
            if old and not old.done():
                old.cancel()
        else:
            session = {
                "chat_type": chat_type,
                "chat_id": str(chat_id),
                "first_ts": now,
                "last_ts": now,
                "first_id": message_id,
                "last_id": message_id,
                "hits": 1,
                "keyword": hit,
            }
            self._pending[key] = session
        token = time.time_ns()
        session["token"] = token
        delay = max(10, min(3600, int(self.plugin.cfg.get("report.delay_sec", 300) or 300)))
        session["task"] = asyncio.create_task(self._wait_and_fire(key, token, delay))
        if self.plugin.logger:
            self.plugin.logger.info(
                "neko_qq: report trigger %s hit=%s delay=%ss", key, hit, delay
            )

    async def _wait_and_fire(self, key: str, token: int, delay: int) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        session = self._pending.get(key)
        if not session or session.get("token") != token:
            return
        self._pending.pop(key, None)
        try:
            await self._fire(session)
        except Exception as exc:  # noqa: BLE001
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: report failed: %s", exc)

    # -- summary / delivery ------------------------------------------------
    def _transcript(
        self,
        chat_type: str,
        chat_id: Any,
        start_ts: float,
        limit: int = 120,
        end_ts: Optional[float] = None,
    ) -> List[str]:
        if end_ts is None:
            rows = self.plugin.sqlite.messages_after(chat_type, chat_id, start_ts, limit=limit)
        else:
            rows = self.plugin.sqlite.messages_between(chat_type, chat_id, start_ts, end_ts, limit=limit)
        lines: List[str] = []
        for row in rows:
            text = (row.get("text") or "").strip()
            if not text:
                continue
            who = row.get("name") or ("bot" if row.get("role") == "assistant" else str(row.get("qq") or ""))
            lines.append(f"[{fmt_ts(row.get('ts'))}] {who}: {text}")
        return lines

    async def _summary(self, chat_type: str, chat_id: Any, lines: List[str], keyword: str) -> str:
        if not lines:
            return ""
        body = "\n".join(lines)[-8000:]
        prompt = (
            f"聊天：{self._chat_label(chat_type, chat_id)}\n"
            f"触发关键词：{keyword}\n"
            f"记录（按时间顺序）：\n{body}"
        )
        try:
            answer = await self.plugin.llm.ask(REPORT_SYSTEM, prompt, max_tokens=700, purpose="report")
        except Exception as exc:  # noqa: BLE001
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: report summary failed: %s", exc)
            answer = ""
        answer = strip_favor_tags((answer or "").strip())
        if not answer:
            answer = "汇报：\n" + "\n".join(lines[-8:])
        return answer[:1600]

    async def _pick_channel(self, summary: str) -> str:
        channel = str(self.plugin.cfg.get("report.channel", "private") or "private")
        if channel != "random":
            return channel
        try:
            answer = await self.plugin.llm.ask(
                CHANNEL_SYSTEM,
                f"汇报内容：\n{summary[:1200]}",
                max_tokens=8,
                temperature=0.2,
                purpose="report",
            )
            low = (answer or "").strip().lower()
            if "email" in low or "邮件" in low:
                return "email"
        except Exception:  # noqa: BLE001
            pass
        return "private"

    def _title(self, session: Dict[str, Any]) -> str:
        return f"【N.E.K.O. 汇报】{self._chat_label(session['chat_type'], session['chat_id'])}"

    async def _deliver(self, session: Dict[str, Any], summary: str, keyword: str) -> Dict[str, Any]:
        channel = await self._pick_channel(summary)
        results: Dict[str, Any] = {"channel": channel, "private": None, "email": None}
        if channel in ("private", "both"):
            owner = self._owner()
            if owner:
                if self.plugin.cfg.get("dry_run", False):
                    results["private"] = {"ok": True, "dry_run": True}
                else:
                    try:
                        resp = await self.plugin.onebot.send_private(owner, f"{self._title(session)}\n\n{summary}")
                        results["private"] = {"ok": bool(resp and resp.get("status") == "ok"), "response": resp}
                    except Exception as exc:  # noqa: BLE001
                        results["private"] = {"ok": False, "error": str(exc)}
            else:
                results["private"] = {"ok": False, "error": "没有设置主人 QQ"}
        if channel in ("email", "both"):
            target = self._email_target()
            if not target:
                results["email"] = {"ok": False, "error": "没有汇报邮箱，也没有已绑定邮箱"}
            elif not self.plugin.mail.configured():
                results["email"] = {
                    "ok": False,
                    "error": "邮箱未配置或缺少 SMTP 授权码，请到「QQ 邮箱」页填写地址和授权码",
                }
            else:
                subject = self._title(session) + (f" · {keyword}" if keyword else "")
                results["email"] = await self.plugin.mail.send_report(target, subject, summary)
        if channel == "both" and not (results["private"] or {}).get("ok") and not (results["email"] or {}).get("ok"):
            results["ok"] = False
        else:
            results["ok"] = any((results[k] or {}).get("ok") for k in ("private", "email") if isinstance(results.get(k), dict))
        return results

    async def _fire(self, session: Dict[str, Any]) -> Dict[str, Any]:
        chat_type = session["chat_type"]
        chat_id = session["chat_id"]
        keyword = str(session.get("keyword") or "")
        limit = max(10, min(300, int(self.plugin.cfg.get("report.max_messages", 120) or 120)))
        end_ts = float(session.get("last_ts") or time.time())
        last_id = session.get("last_id")
        if last_id not in (None, ""):
            stored = self.plugin.sqlite.message_ts(last_id)
            if stored:
                end_ts = stored
        lines = self._transcript(
            chat_type,
            chat_id,
            float(session["first_ts"]),
            limit=limit,
            end_ts=end_ts + 0.001,
        )
        if not lines:
            return {"ok": False, "error": "没有可汇报的消息"}
        summary = await self._summary(chat_type, chat_id, lines, keyword)
        outcome = await self._deliver(session, summary, keyword)
        errors = [
            str(part.get("error") or "")
            for part in (outcome.get("private"), outcome.get("email"))
            if isinstance(part, dict) and part.get("error")
        ]
        outcome["error"] = "；".join(errors)
        outcome["summary"] = summary
        record = {
            "ts": time.time(),
            "chat_type": chat_type,
            "chat_id": chat_id,
            "keyword": keyword,
            "hits": session.get("hits", 1),
            "channel": outcome.get("channel"),
            "summary": summary[:600],
            "ok": outcome.get("ok"),
            "error": outcome.get("error", ""),
        }
        try:
            self.plugin.sqlite.set_kv("report:last", record)
        except Exception:  # noqa: BLE001
            pass
        if self.plugin.logger:
            self.plugin.logger.info(
                "neko_qq: report sent %s/%s via %s ok=%s",
                chat_type, chat_id, outcome.get("channel"), outcome.get("ok"),
            )
        return outcome

    # -- debug / manual ----------------------------------------------------
    async def preview(self, chat_type: str, chat_id: Any, limit: int = 80) -> Dict[str, Any]:
        start = time.time() - 86400
        lines = self._transcript(chat_type, chat_id, start, limit=max(10, min(300, int(limit or 80))))
        keyword = ""
        words = self.plugin.cfg.string_list("report.keywords")
        summary = await self._summary(chat_type, chat_id, lines, keyword or "、".join(words[:5]))
        return {"chat": self._chat_label(chat_type, chat_id), "lines": lines[-60:], "summary": summary}

    def cancel_pending(self, chat_type: str, chat_id: Any) -> int:
        """Drop a scheduled keyword report for this chat, if any."""
        key = f"{chat_type}:{str(chat_id)}"
        session = self._pending.pop(key, None)
        if not session:
            return 0
        task = session.get("task")
        if task and not task.done():
            task.cancel()
        return 1

    async def force(self, chat_type: str, chat_id: Any) -> Dict[str, Any]:
        now = time.time()
        session = {
            "chat_type": chat_type if chat_type in ("private", "group") else "private",
            "chat_id": str(chat_id),
            "first_ts": now - 86400,
            "last_ts": now,
            "hits": 1,
            "keyword": "手动测试",
        }
        if self.plugin.logger:
            self.plugin.logger.info(
                "neko_qq: report manual fire %s:%s (no debounce)", session["chat_type"], session["chat_id"]
            )
        return await self._fire(session)

    def stop(self) -> None:
        self._closed = True
        for session in list(self._pending.values()):
            task = session.get("task")
            if task and not task.done():
                task.cancel()
        self._pending.clear()
