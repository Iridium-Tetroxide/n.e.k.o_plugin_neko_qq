"""QQ Mail: check the inbox over IMAP, filter by a subject prefix, optionally auto-reply."""
from __future__ import annotations

import asyncio
import imaplib
import smtplib
import ssl
import time
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Any, Dict, List, Optional

from ..core.util import fmt_ts, html_to_text, truncate_chars

LIMIT_WINDOWS = {"10m": 600, "1h": 3600, "5h": 18000, "1d": 86400}
LIMIT_LABELS = {"10m": "十分钟", "1h": "一小时", "5h": "五小时", "1d": "一天"}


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
    def limit_allowed(self) -> Dict[str, Any]:
        limits = self.plugin.cfg.get("mail.limits", {}) or {}
        detail = {}
        blocked_by = ""
        for key, seconds in LIMIT_WINDOWS.items():
            try:
                limit = int(limits.get(key, 0))
            except (TypeError, ValueError):
                limit = 0
            used = self.plugin.sqlite.count_mail(seconds)
            detail[key] = {"limit": limit, "used": used}
            if limit == -1:
                blocked_by = blocked_by or key
            elif limit > 0 and used >= limit:
                blocked_by = blocked_by or key
        return {"allowed": not blocked_by, "blocked_by": blocked_by, "detail": detail}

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
                if not self._matches(row["subject"], row["body"]):
                    continue
                matched += 1
                gate = self.limit_allowed()
                if not gate["allowed"]:
                    skipped_limit += 1
                    break
                subject = truncate_chars(row["subject"], cfg.get("mail.max_title_chars", 0))
                body = truncate_chars(row["body"], cfg.get("mail.max_body_chars", 0))
                sender_address = self._sender_address(row["from"])
                entry: Dict[str, Any] = {
                    "uid": uid,
                    "from": row["from"],
                    "subject": subject,
                    "body": body,
                    "date": row["date"],
                    "replied": False,
                }
                if cfg.get("mail.auto_reply", False) and sender_address and not cfg.get("dry_run", False):
                    try:
                        text = await self._compose_reply(sender_address, subject, body)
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

    async def _compose_reply(self, sender: str, subject: str, body: str) -> str:
        cfg = self.plugin.cfg
        template = str(cfg.get("mail.auto_reply_template", "") or "")
        if template.strip():
            text = (
                template.replace("{sender}", sender)
                .replace("{subject}", subject)
                .replace("{body}", body)
                .replace("{name}", self.plugin.persona.name())
            )
            return text.strip()
        provider = self.plugin.llm.resolve("private", sender)
        if not provider:
            return ""
        system = self.plugin.persona.system_prompt("private", sender, sender)
        messages = self.plugin.persona.mail_reply_prompt(subject, body, sender)
        answer = await self.plugin.llm.complete(provider, system, messages, max_tokens=400)
        return (answer or "").strip()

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
