"""QQ Mail: check the inbox over IMAP, filter by a subject prefix, optionally auto-reply."""
from __future__ import annotations

import asyncio
import imaplib
import re
import secrets
import smtplib
import ssl
import time
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Any, Dict, List, Optional

from ..core.util import fmt_ts, html_to_text, strip_favor_tags, strip_quoted_body, truncate_chars

LIMIT_WINDOWS = {"10m": 600, "1h": 3600, "5h": 18000, "1d": 86400}
LIMIT_LABELS = {"10m": "十分钟", "1h": "一小时", "5h": "五小时", "1d": "一天"}
BIND_RE = re.compile(r"绑定\s*QQ\s*[:：]?\s*(\d{5,12})", re.IGNORECASE)


def _decode(value: Any) -> str:
    if value is None:
        return ""
    try:
        return str(make_header(decode_header(str(value)))).strip()
    except Exception:  # noqa: BLE001
        return str(value).strip()


def _loads(raw: bytes) -> Any:
    try:
        return BytesParser(policy=policy.default).parsebytes(raw)
    except Exception:  # noqa: BLE001
        return None


class MailService:
    def __init__(self, plugin):
        self.plugin = plugin
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self.last_error = ""
        self.last_check: Dict[str, Any] = {}
        self._checking = asyncio.Lock()

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="neko_qq_mail")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    async def _loop(self) -> None:
        await asyncio.sleep(90)
        while not self._stop.is_set():
            interval = max(1, int(self.plugin.cfg.get("mail.poll_minutes", 10) or 10)) * 60
            try:
                if self.plugin.cfg.get("mail.enabled", False):
                    await self.check()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: mail check failed: %s", exc)
            await asyncio.sleep(interval)

    def configured(self) -> bool:
        cfg = self.plugin.cfg
        return bool(str(cfg.get("mail.address", "") or "").strip() and str(cfg.get("mail.auth_code", "") or "").strip())

    # -- rate limiting -----------------------------------------------------
    def _reset_ts(self) -> float:
        try:
            return float(self.plugin.sqlite.get_kv("quota_reset:mail", 0) or 0)
        except Exception:  # noqa: BLE001
            return 0.0

    def limit_allowed(self) -> Dict[str, Any]:
        limits = self.plugin.cfg.get("mail.limits", {}) or {}
        detail = {}
        blocked_by = ""
        now = time.time()
        reset_at = self._reset_ts()
        for key, seconds in LIMIT_WINDOWS.items():
            try:
                limit = int(limits.get(key, 0))
            except (TypeError, ValueError):
                limit = 0
            used = self.plugin.sqlite.count_mail_since(max(now - seconds, reset_at))
            detail[key] = {"limit": limit, "used": used}
            if limit == -1:
                blocked_by = blocked_by or key
            elif limit > 0 and used >= limit:
                blocked_by = blocked_by or key
        return {"allowed": not blocked_by, "blocked_by": blocked_by, "detail": detail}

    def reset_quota(self) -> Dict[str, Any]:
        self.plugin.sqlite.set_kv("quota_reset:mail", time.time())
        return {"ok": True, "limits": self.limit_allowed()}

    # -- IMAP --------------------------------------------------------------
    @staticmethod
    def _imap_login(cfg: Dict[str, Any]):
        host = str(cfg.get("mail.imap_host", "imap.qq.com") or "imap.qq.com")
        port = int(cfg.get("mail.imap_port", 993) or 993)
        conn = imaplib.IMAP4_SSL(host, port, timeout=30)
        # QQ Mail requires the IMAP ID command before select.
        try:
            conn.xatom(
                "ID",
                '("name" "neko_qq" "version" "1.0.0" "vendor" "neko" "contact" "neko")',
            )
        except Exception:  # noqa: BLE001
            pass
        conn.login(str(cfg.get("mail.address")), str(cfg.get("mail.auth_code")))
        return conn

    def _fetch_mail_sync(self, cfg: Dict[str, Any], limit: int = 25) -> List[Dict[str, Any]]:
        conn = self._imap_login(cfg)
        rows: List[Dict[str, Any]] = []
        try:
            conn.select("INBOX", readonly=False)
            typ, data = conn.uid("search", None, "UNSEEN")
            if typ != "OK" or not data:
                return rows
            uids = [u.decode() if isinstance(u, bytes) else str(u) for u in data[0].split() if u]
            for uid in uids[-limit:]:
                typ, payload = conn.uid("fetch", uid, "(BODY.PEEK[])")
                if typ != "OK" or not payload:
                    continue
                raw = b""
                for part in payload:
                    if isinstance(part, tuple):
                        for chunk in part:
                            if isinstance(chunk, bytes) and len(chunk) > len(raw):
                                raw = chunk
                    elif isinstance(part, bytes) and len(part) > len(raw) and not part.startswith(b")"):
                        raw = part
                if not raw:
                    continue
                msg = _loads(raw)
                if msg is None:
                    continue
                body = self._body_text(msg)
                rows.append(
                    {
                        "uid": uid,
                        "subject": _decode(msg.get("Subject")),
                        "from": _decode(msg.get("From")),
                        "to": _decode(msg.get("To")),
                        "date": _decode(msg.get("Date")),
                        "message_id": _decode(msg.get("Message-ID")),
                        "body": body,
                    }
                )
        finally:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
        return rows

    @staticmethod
    def _body_text(msg: Any) -> str:
        try:
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/plain" and "attachment" not in str(
                        part.get("Content-Disposition") or ""
                    ):
                        content = part.get_content()
                        if content:
                            return str(content)
                for part in msg.walk():
                    if part.get_content_type() == "text/html":
                        content = part.get_content()
                        if content:
                            return html_to_text(str(content))
                return ""
            content = msg.get_content()
            text = str(content or "")
            if msg.get_content_type() == "text/html":
                text = html_to_text(text)
            return text
        except Exception:  # noqa: BLE001
            return ""

    def _mark_seen_sync(self, cfg: Dict[str, Any], uid: str) -> None:
        conn = self._imap_login(cfg)
        try:
            conn.select("INBOX", readonly=False)
            conn.uid("store", uid, "+FLAGS", "(\\Seen)")
        finally:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass

    # -- SMTP --------------------------------------------------------------
    def _reply_sync(self, cfg: Dict[str, Any], to_addr: str, subject: str, body: str, in_reply_to: str = "") -> None:
        host = str(cfg.get("mail.smtp_host", "smtp.qq.com") or "smtp.qq.com")
        port = int(cfg.get("mail.smtp_port", 465) or 465)
        msg = EmailMessage()
        msg["From"] = str(cfg.get("mail.address"))
        msg["To"] = to_addr
        clean_subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"
        msg["Subject"] = clean_subject
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = in_reply_to
        msg.set_content(body)
        context = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=30, context=context) as smtp:
                smtp.login(str(cfg.get("mail.address")), str(cfg.get("mail.auth_code")))
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as smtp:
                smtp.starttls(context=context)
                smtp.login(str(cfg.get("mail.address")), str(cfg.get("mail.auth_code")))
                smtp.send_message(msg)

    def _send_report_sync(self, cfg: Dict[str, Any], to_addr: str, subject: str, body: str) -> None:
        host = str(cfg.get("mail.smtp_host", "smtp.qq.com") or "smtp.qq.com")
        port = int(cfg.get("mail.smtp_port", 465) or 465)
        msg = EmailMessage()
        msg["From"] = str(cfg.get("mail.address"))
        msg["To"] = to_addr
        msg["Subject"] = subject
        msg.set_content(body)
        context = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=30, context=context) as smtp:
                smtp.login(str(cfg.get("mail.address")), str(cfg.get("mail.auth_code")))
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as smtp:
                smtp.starttls(context=context)
                smtp.login(str(cfg.get("mail.address")), str(cfg.get("mail.auth_code")))
                smtp.send_message(msg)

    async def send_report(self, to_addr: str, subject: str, body: str) -> Dict[str, Any]:
        cfg = self.plugin.cfg
        if not self.configured():
            return {"ok": False, "error": "还没有填写邮箱地址或授权码"}
        to_addr = (to_addr or "").strip()
        if not to_addr:
            return {"ok": False, "error": "没有汇报邮箱地址"}
        try:
            await asyncio.to_thread(self._send_report_sync, cfg, to_addr, subject, body)
            return {"ok": True, "to": to_addr}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    async def test_send(self, to_addr: str) -> Dict[str, Any]:
        """Send a short SMTP test message and return the real error if it fails."""
        cfg = self.plugin.cfg
        if not self.configured():
            return {"ok": False, "error": "还没有填写邮箱地址或 SMTP 授权码"}
        to_addr = (to_addr or "").strip() or str(cfg.get("mail.address", "")).strip()
        try:
            await asyncio.to_thread(
                self._send_report_sync,
                cfg,
                to_addr,
                "【N.E.K.O.】发信测试",
                "这是一封测试邮件。如果你收到了，说明插件的 SMTP 配置可用，汇报可以选择「邮件」。",
            )
            return {"ok": True, "to": to_addr}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # -- main check --------------------------------------------------------
    def mail_reading_disabled(self) -> bool:
        limits = self.plugin.cfg.get("mail.limits", {}) or {}
        try:
            return all(int(limits.get(key, 0)) == -1 for key in LIMIT_WINDOWS)
        except (TypeError, ValueError):
            return False

    def _prefix(self) -> str:
        return str(self.plugin.cfg.get("mail.prefix", "[to-neko]") or "[to-neko]")

    def _matches(self, subject: str, body: str) -> bool:
        prefix = self._prefix().strip().lower()
        if not prefix:
            return True
        return subject.strip().lower().startswith(prefix) or body.strip().lower().startswith(prefix)

    async def check(self, force: bool = False) -> Dict[str, Any]:
        cfg = self.plugin.cfg
        if not self.configured():
            return {"ok": False, "error": "还没有填写邮箱地址或授权码"}
        if not cfg.get("mail.enabled", False) and not force:
            return {"ok": False, "error": "邮件功能未开启"}
        if self.mail_reading_disabled():
            return {"ok": False, "error": "邮件读取已被限速全部关闭（-1）"}
        if self._checking.locked():
            return {"ok": False, "error": "上一次检查还没结束"}
        async with self._checking:
            started = time.time()
            try:
                rows = await asyncio.to_thread(self._fetch_mail_sync, cfg, 25)
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                return {"ok": False, "error": f"IMAP 登录或收取失败：{exc}"}
            entries: List[Dict[str, Any]] = []
            matched = 0
            skipped_seen = 0
            skipped_limit = 0
            replies = 0
            for row in rows:
                uid = row["uid"]
                if self.plugin.sqlite.mail_seen(uid):
                    skipped_seen += 1
                    continue
                # 绑定邮件不强制带收件前缀：否则用户改个主题就收不到验证码回信。
                intent = BIND_RE.search(row["body"] or "")
                if not self._matches(row["subject"], row["body"]) and not intent:
                    continue
                matched += 1
                gate = self.limit_allowed()
                if not gate["allowed"]:
                    skipped_limit += 1
                    break
                raw_body = row["body"]
                subject = truncate_chars(row["subject"], cfg.get("mail.max_title_chars", 0))
                body = truncate_chars(strip_quoted_body(raw_body), cfg.get("mail.max_body_chars", 0))
                sender_address = self._sender_address(row["from"])
                entry: Dict[str, Any] = {
                    "uid": uid,
                    "from": row["from"],
                    "subject": subject,
                    "body": body,
                    "date": row["date"],
                    "replied": False,
                }
                binding = self.plugin.sqlite.get_mail_binding(sender_address) if sender_address else None
                intent = BIND_RE.search(raw_body or "")
                auto = bool(cfg.get("mail.auto_reply", False)) and bool(sender_address) and not cfg.get("dry_run", False)
                if intent and sender_address:
                    qq = intent.group(1)
                    text, status = self._binding_reply(sender_address, qq, binding)
                    entry["binding"] = status
                    if auto and text:
                        try:
                            await asyncio.to_thread(
                                self._reply_sync, cfg, sender_address, subject or "绑定 QQ", text, row["message_id"]
                            )
                            entry["replied"] = True
                            entry["reply_text"] = text
                            replies += 1
                        except Exception as exc:  # noqa: BLE001
                            entry["reply_error"] = str(exc)
                            self.last_error = str(exc)
                elif not binding or binding.get("status") != "verified":
                    text = self._bind_required_text(sender_address)
                    entry["binding"] = "required"
                    if auto and text:
                        try:
                            await asyncio.to_thread(
                                self._reply_sync, cfg, sender_address, subject or "绑定 QQ", text, row["message_id"]
                            )
                            entry["replied"] = True
                            entry["reply_text"] = text
                            replies += 1
                        except Exception as exc:  # noqa: BLE001
                            entry["reply_error"] = str(exc)
                            self.last_error = str(exc)
                else:
                    qq = str(binding.get("qq") or "")
                    entry["binding"] = "verified"
                    entry["qq"] = qq
                    if auto:
                        try:
                            text = await self._compose_reply(sender_address, subject, body, qq=qq)
                            if text:
                                await asyncio.to_thread(
                                    self._reply_sync, cfg, sender_address, subject, text, row["message_id"]
                                )
                                entry["replied"] = True
                                entry["reply_text"] = text
                                replies += 1
                        except Exception as exc:  # noqa: BLE001
                            entry["reply_error"] = str(exc)
                            self.last_error = str(exc)
                    if qq and body:
                        try:
                            note = f"邮件《{subject}》来自 {sender_address}：{truncate_chars(body, 240)}"
                            self.plugin.sqlite.add_memory("personal", qq, note, kind="mail")
                        except Exception:  # noqa: BLE001
                            pass
                self.plugin.sqlite.mark_mail_seen(uid)
                self.plugin.sqlite.log_mail(uid, row["from"], row["subject"], bool(entry.get("replied")))
                if cfg.get("mail.mark_seen", True) and not cfg.get("dry_run", False):
                    try:
                        await asyncio.to_thread(self._mark_seen_sync, cfg, uid)
                    except Exception as exc:  # noqa: BLE001
                        entry["mark_seen_error"] = str(exc)
                entries.append(entry)
            self.last_check = {
                "at": started,
                "scanned": len(rows),
                "matched": matched,
                "processed": len(entries),
                "replies": replies,
                "skipped_seen": skipped_seen,
                "skipped_limit": skipped_limit,
            }
            if entries:
                await self._notify(entries)
            return {"ok": True, **self.last_check, "entries": entries}

    @staticmethod
    def _sender_address(value: str) -> str:
        text = str(value or "")
        if "<" in text and ">" in text:
            return text.split("<", 1)[1].split(">", 1)[0].strip()
        return text.strip()

    async def _compose_reply(self, sender: str, subject: str, body: str, qq: Any = None) -> str:
        cfg = self.plugin.cfg
        template = str(cfg.get("mail.auto_reply_template", "") or "")
        if template.strip():
            text = (
                template.replace("{sender}", sender)
                .replace("{subject}", subject)
                .replace("{body}", body)
                .replace("{name}", self.plugin.persona.name())
            )
            return strip_favor_tags(text)
        provider = self.plugin.llm.resolve("private", qq or sender)
        if not provider:
            return ""
        trust = await self.plugin.trust.get(qq) if qq else None
        system = self.plugin.persona.mail_system_prompt(qq, sender, trust)
        messages = self.plugin.persona.mail_reply_prompt(subject, strip_quoted_body(body), sender)
        answer = await self.plugin.llm.complete(provider, system, messages, max_tokens=400)
        return strip_favor_tags(answer or "")

    # -- email binding -----------------------------------------------------
    @staticmethod
    def _new_code() -> str:
        return "".join(str(secrets.randbelow(10)) for _ in range(8))

    def _binding_reply(self, email: str, qq: str, binding: Optional[Dict[str, Any]]) -> tuple[str, str]:
        if binding and binding.get("status") == "verified":
            if str(binding.get("qq")) == str(qq):
                return (f"这个邮箱已经和 QQ {qq} 绑定好了，不需要重复绑定。", "already")
            return (
                f"这个邮箱已经绑定 QQ {binding.get('qq')}。一个邮箱只能绑一个 QQ；"
                "如果要更换，请先在插件设置页解绑，再重新发信申请。",
                "conflict-email",
            )
        other = self.plugin.sqlite.mail_binding_by_qq(qq)
        if other and str(other.get("email", "")).lower() != email.lower():
            return (f"QQ {qq} 已经绑定了邮箱 {other.get('email')}，一个 QQ 只能绑一个邮箱。", "conflict-qq")
        code = self._new_code()
        self.plugin.sqlite.upsert_mail_binding(email, qq, code, "pending")
        text = (
            f"已经收到绑定请求：{email} → QQ {qq}\n\n"
            f"验证码：{code}\n\n"
            "请在 24 小时内用这个 QQ 完成验证：\n"
            f"· 私聊我，发送：验证码 {code}\n"
            f"· 或者在群里 @我，发送：验证码 {code}\n\n"
            f"验证通过后，这个邮箱的来信会记入 QQ {qq} 的个人记忆，和 QQ 聊天共用同一份记忆；"
            "一个邮箱只能绑定一个 QQ。\n"
            "验证完成前，我不会读取或回复邮件正文。\n\n"
            "如果这不是你本人的操作，忽略这封邮件即可。"
        )
        return (text, "pending")

    def _bind_required_text(self, email: str) -> str:
        return (
            f"这个邮箱（{email}）还没有绑定 QQ，所以我暂时不会读取或回复邮件内容。\n\n"
            "绑定方法：直接回复这封邮件，在正文里写一行：\n"
            "绑定QQ：你的QQ号\n\n"
            "我会回一封带 8 位验证码的邮件；用这个 QQ 私聊我，或在群里 @我 发送"
            "「验证码 XXXXXXXX」即可完成绑定。\n"
            "一个邮箱只能绑定一个 QQ，绑定后邮件会记入该 QQ 的个人记忆。"
        )

    async def verify_code(self, code: str, qq: Any) -> Optional[Dict[str, Any]]:
        """Called from the QQ message handler; returns a reply string when the code matched."""
        pending = self.plugin.sqlite.mail_binding_by_code(code)
        if not pending:
            return None
        if time.time() - float(pending.get("created_ts") or 0) > 86400:
            return {"ok": False, "text": "这个验证码已经过期了，请重新发一封邮件申请绑定。"}
        if str(pending.get("qq")) != str(qq):
            return {"ok": False, "text": "这个验证码不是发给当前 QQ 的，请用收到验证码的那个 QQ 来验证。"}
        email = str(pending.get("email") or "")
        other = self.plugin.sqlite.mail_binding_by_qq(qq)
        if other and str(other.get("email", "")).lower() != email.lower():
            return {"ok": False, "text": f"这个 QQ 已经绑定了邮箱 {other.get('email')}，请先在设置页解绑。"}
        self.plugin.sqlite.verify_mail_binding(email, qq)
        try:
            await self.notify_binding_verified(email, qq)
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
        return {
            "ok": True,
            "email": email,
            "text": (
                f"绑定成功：{email} ↔ QQ {qq}。\n"
                "以后这个邮箱的来信会记进你的个人记忆里，和 QQ 聊天共用；邮件回复也会用这份记忆。"
            ),
        }

    async def notify_binding_verified(self, email: str, qq: Any) -> None:
        cfg = self.plugin.cfg
        if not self.configured() or cfg.get("dry_run", False):
            return
        text = (
            f"绑定成功：{email} ↔ QQ {qq}。\n\n"
            "之后这个邮箱的来信会记入该 QQ 的个人记忆，和 QQ 聊天共用；"
            "发信时请继续在标题或正文开头保留 "
            f"{self._prefix()}。"
        )
        await asyncio.to_thread(self._reply_sync, cfg, email, "绑定成功", text, "")

    def bindings(self) -> List[Dict[str, Any]]:
        rows = self.plugin.sqlite.list_mail_bindings()
        for row in rows:
            qq = str(row.get("qq") or "")
            row["name"] = self.plugin.sqlite.latest_name(qq) if qq else ""
            row["created"] = fmt_ts(row.get("created_ts"))
            row["verified"] = fmt_ts(row.get("verified_ts")) if row.get("verified_ts") else ""
        return rows

    def unbind(self, email: str) -> Dict[str, Any]:
        row = self.plugin.sqlite.get_mail_binding(email)
        if not row:
            return {"ok": False, "error": "没有这个邮箱的绑定记录"}
        self.plugin.sqlite.delete_mail_binding(email)
        return {"ok": True, "email": email}

    async def _notify(self, entries: List[Dict[str, Any]]) -> None:
        cfg = self.plugin.cfg
        lines = []
        for entry in entries:
            flag = "已回复" if entry.get("replied") else "未回复"
            lines.append(f"· {entry['subject'][:40]}（{flag}）")
        summary = f"收到 {len(entries)} 封带 {self._prefix()} 的邮件：\n" + "\n".join(lines)
        if cfg.get("mail.notify_owner", True):
            await self.plugin.bot.notify_owner(summary)
        if cfg.get("mail.notify_neko", False):
            try:
                await self.plugin.ctx.push_message(
                    source="neko_qq_mail",
                    visibility=["chat"],
                    ai_behavior="respond",
                    parts=[{"type": "text", "text": summary}],
                    priority=5,
                )
            except Exception as exc:  # noqa: BLE001
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: mail push to neko failed: %s", exc)

    # -- status ------------------------------------------------------------
    async def status(self) -> Dict[str, Any]:
        cfg = self.plugin.cfg
        gate = self.limit_allowed()
        return {
            "enabled": bool(cfg.get("mail.enabled", False)),
            "configured": self.configured(),
            "address": cfg.get("mail.address", ""),
            "prefix": self._prefix(),
            "auto_reply": bool(cfg.get("mail.auto_reply", False)),
            "limits": gate,
            "read_today": self.plugin.sqlite.count_mail(86400),
            "last_check": self.last_check,
            "last_at_text": fmt_ts(self.last_check.get("at", 0)) if self.last_check else "",
            "recent": self.plugin.sqlite.recent_mail(15),
            "last_error": self.last_error,
            "imap_valid": None if not self.configured() else await asyncio.to_thread(self._imap_ok, cfg),
        }

    def _imap_ok(self, cfg: Dict[str, Any]) -> Any:
        try:
            conn = self._imap_login(cfg)
            try:
                conn.select("INBOX", readonly=True)
            finally:
                conn.logout()
            return True
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            return str(exc)
