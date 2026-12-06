"""SQLite persistence: messages, memories, favorability and every rate counter."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional


def _day_start(ts: Optional[float] = None) -> float:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time())
    return dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)

    @contextmanager
    def _conn(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init(self) -> None:
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_type TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    qq TEXT DEFAULT '',
                    name TEXT DEFAULT '',
                    text TEXT DEFAULT '',
                    role TEXT DEFAULT 'user',
                    message_id TEXT DEFAULT '',
                    media TEXT DEFAULT '',
                    ts REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_type, chat_id, ts);
                CREATE INDEX IF NOT EXISTS idx_messages_qq ON messages(qq, ts);

                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    kind TEXT DEFAULT 'note',
                    ts REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories(scope, scope_id, ts);

                CREATE TABLE IF NOT EXISTS favor (
                    qq TEXT PRIMARY KEY,
                    value REAL DEFAULT 0,
                    updated REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS favor_daily (
                    qq TEXT NOT NULL,
                    day TEXT NOT NULL,
                    gain REAL DEFAULT 0,
                    loss REAL DEFAULT 0,
                    PRIMARY KEY (qq, day)
                );

                CREATE TABLE IF NOT EXISTS image_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    qq TEXT DEFAULT '',
                    prompt TEXT DEFAULT '',
                    ts REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_image_usage_ts ON image_usage(ts);

                CREATE TABLE IF NOT EXISTS reply_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_type TEXT DEFAULT '',
                    chat_id TEXT DEFAULT '',
                    ts REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_reply_usage_ts ON reply_usage(ts);

                CREATE TABLE IF NOT EXISTS kv (
                    k TEXT PRIMARY KEY,
                    v TEXT
                );

                CREATE TABLE IF NOT EXISTS mail_seen (
                    uid TEXT PRIMARY KEY,
                    ts REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mail_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    uid TEXT DEFAULT '',
                    sender TEXT DEFAULT '',
                    subject TEXT DEFAULT '',
                    replied INTEGER DEFAULT 0,
                    ts REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mail_bindings (
                    email TEXT PRIMARY KEY,
                    qq TEXT NOT NULL DEFAULT '',
                    code TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_ts REAL NOT NULL,
                    verified_ts REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_mail_bindings_qq ON mail_bindings(qq);
                CREATE INDEX IF NOT EXISTS idx_mail_bindings_code ON mail_bindings(code);

                CREATE TABLE IF NOT EXISTS qzone_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content TEXT DEFAULT '',
                    tid TEXT DEFAULT '',
                    ts REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bili_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT DEFAULT '',
                    bvid TEXT DEFAULT '',
                    detail TEXT DEFAULT '',
                    ts REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS proactive_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT DEFAULT '',
                    ts REAL NOT NULL
                );
                """
            )
            cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(messages)")}
            if "media" not in cols:
                conn.execute("ALTER TABLE messages ADD COLUMN media TEXT DEFAULT ''")

    # -- messages ----------------------------------------------------------
    def add_message(
        self,
        chat_type: str,
        chat_id: Any,
        text: str,
        qq: Any = "",
        name: str = "",
        role: str = "user",
        message_id: Any = "",
        media: Optional[List[str]] = None,
        ts: Optional[float] = None,
    ) -> None:
        payload = ""
        if media:
            payload = json.dumps([str(url) for url in media if url][:4], ensure_ascii=False)
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO messages(chat_type, chat_id, qq, name, text, role, message_id, media, ts) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    chat_type,
                    str(chat_id),
                    str(qq or ""),
                    name or "",
                    text or "",
                    role,
                    str(message_id or ""),
                    payload,
                    ts or time.time(),
                ),
            )

    def recent_messages(self, chat_type: str, chat_id: Any, limit: int = 50) -> List[Dict[str, Any]]:
        limit = max(1, min(500, int(limit)))
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM messages WHERE chat_type=? AND chat_id=? ORDER BY ts DESC, id DESC LIMIT ?) ORDER BY ts ASC, id ASC",
                (chat_type, str(chat_id), limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def late_night_stats(self, qq: Any, start_hour: int = 23, end_hour: int = 6, days: int = 14) -> Dict[str, Any]:
        """Aggregate a QQ's late-night private activity.

        A "night" is keyed by the date before 12:00, so 23:00 and 01:00 of the
        next calendar day count as one night. Only user messages are counted.
        """
        days = max(1, min(90, int(days)))
        start_hour = max(0, min(23, int(start_hour)))
        end_hour = max(0, min(24, int(end_hour)))
        cutoff = time.time() - days * 86400
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT ts FROM messages WHERE chat_type='private' AND chat_id=? "
                "AND COALESCE(role,'user')='user' AND ts>=? ORDER BY ts ASC",
                (str(qq), cutoff),
            ).fetchall()
        nights: Dict[Any, List[float]] = {}
        for row in rows:
            ts = float(row[0])
            dt = datetime.fromtimestamp(ts)
            hour = dt.hour
            in_window = (hour >= start_hour or hour < end_hour) if start_hour > end_hour else (start_hour <= hour < end_hour)
            if not in_window:
                continue
            key = (dt - timedelta(hours=12)).date()
            nights.setdefault(key, []).append(ts)
        spans = [(max(items) - min(items)) / 60.0 for items in nights.values()]
        return {
            "qq": str(qq),
            "days": days,
            "nights": len(nights),
            "messages": sum(len(items) for items in nights.values()),
            "longest_minutes": round(max(spans), 1) if spans else 0.0,
            "last_night": max(nights).isoformat() if nights else "",
            "recent_nights": [str(k) for k in sorted(nights)[-7:]],
        }

    def recent_media(self, chat_type: str, chat_id: Any, limit: int = 30) -> List[str]:
        """Return image URLs from the newest messages of a chat (newest first)."""
        limit = max(1, min(200, int(limit)))
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT media FROM messages WHERE chat_type=? AND chat_id=? AND media<>'' "
                "ORDER BY ts DESC, id DESC LIMIT ?",
                (chat_type, str(chat_id), limit),
            ).fetchall()
        urls: List[str] = []
        for row in rows:
            try:
                items = json.loads(row["media"] or "[]")
            except (TypeError, ValueError):
                items = []
            for url in items:
                url = str(url or "")
                if url and url not in urls:
                    urls.append(url)
        return urls[:4]

    def messages_after(self, chat_type: str, chat_id: Any, ts: float, limit: int = 200) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE chat_type=? AND chat_id=? AND ts>? ORDER BY ts ASC, id ASC LIMIT ?",
                (chat_type, str(chat_id), float(ts), max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def messages_between(
        self, chat_type: str, chat_id: Any, start_ts: float, end_ts: float, limit: int = 200
    ) -> List[Dict[str, Any]]:
        """Return messages in ``[start_ts, end_ts]``, oldest first.

        If the range holds more rows than ``limit``, the newest ``limit`` rows
        are kept (the mention that closed the window matters most).
        """
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM ("
                " SELECT * FROM messages WHERE chat_type=? AND chat_id=? AND ts>=? AND ts<=?"
                " ORDER BY ts DESC, id DESC LIMIT ?"
                ") ORDER BY ts ASC, id ASC",
                (
                    chat_type,
                    str(chat_id),
                    float(start_ts),
                    float(end_ts),
                    max(1, int(limit)),
                ),
            ).fetchall()
        return [dict(r) for r in rows]

    def message_ts(self, message_id: Any) -> float:
        """Timestamp of a stored message id, or 0 when it is not in the log."""
        if message_id in (None, ""):
            return 0.0
        try:
            key = int(message_id)
        except (TypeError, ValueError):
            return 0.0
        with self._conn() as conn:
            row = conn.execute("SELECT ts FROM messages WHERE message_id=? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
        return float(row["ts"]) if row else 0.0

    def user_messages(self, qq: Any, limit: int = 10) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE qq=? AND role='user' ORDER BY ts DESC, id DESC LIMIT ?",
                (str(qq), max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def count_messages(self, chat_type: Optional[str] = None, chat_id: Any = None) -> int:
        with self._conn() as conn:
            if chat_type is None:
                row = conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM messages WHERE chat_type=? AND chat_id=?",
                    (chat_type, str(chat_id)),
                ).fetchone()
        return int(row["n"]) if row else 0

    def last_bot_message(self, chat_type: str, chat_id: Any) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM messages WHERE chat_type=? AND chat_id=? AND role='assistant' ORDER BY ts DESC LIMIT 1",
                (chat_type, str(chat_id)),
            ).fetchone()
        return dict(row) if row else None

    def chat_overview(self, limit: int = 30) -> List[Dict[str, Any]]:
        limit = max(1, min(200, int(limit)))
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT m.chat_type AS chat_type, m.chat_id AS chat_id,
                       COUNT(*) AS total,
                       SUM(CASE WHEN m.role='user' THEN 1 ELSE 0 END) AS user_count,
                       SUM(CASE WHEN m.role='assistant' THEN 1 ELSE 0 END) AS bot_count,
                       MAX(m.ts) AS last_ts,
                       (SELECT u.text FROM messages u
                         WHERE u.chat_type=m.chat_type AND u.chat_id=m.chat_id AND u.role='user'
                         ORDER BY u.ts DESC, u.id DESC LIMIT 1) AS last_user,
                       (SELECT b.text FROM messages b
                         WHERE b.chat_type=m.chat_type AND b.chat_id=m.chat_id AND b.role='assistant'
                         ORDER BY b.ts DESC, b.id DESC LIMIT 1) AS last_bot
                  FROM messages m
                 GROUP BY m.chat_type, m.chat_id
                 ORDER BY last_ts DESC
                 LIMIT ?
                """,
                (limit,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["total"] = int(item.get("total") or 0)
            item["user_count"] = int(item.get("user_count") or 0)
            item["bot_count"] = int(item.get("bot_count") or 0)
            result.append(item)
        return result

    def count_image_usage(self, since_ts: float) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM image_usage WHERE ts>?", (float(since_ts),)).fetchone()
        return int(row["n"]) if row else 0

    def log_image_usage(self, qq: Any, prompt: str) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO image_usage(qq, prompt, ts) VALUES (?,?,?)", (str(qq or ""), prompt or "", time.time()))

    def recent_image_usage(self, limit: int = 10) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT qq, prompt, ts FROM image_usage ORDER BY ts DESC LIMIT ?", (max(1, int(limit)),)
            ).fetchall()
        return [dict(r) for r in rows]

    def count_reply_usage(self, since_ts: float) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM reply_usage WHERE ts>?", (float(since_ts),)).fetchone()
        return int(row["n"]) if row else 0

    def log_reply_usage(self, chat_type: str, chat_id: Any) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO reply_usage(chat_type, chat_id, ts) VALUES (?,?,?)",
                (str(chat_type or ""), str(chat_id or ""), time.time()),
            )

    # -- memories ----------------------------------------------------------
    def add_memory(self, scope: str, scope_id: Any, text: str, kind: str = "note") -> int:
        text = (text or "").strip()
        if not text:
            return 0
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO memories(scope, scope_id, text, kind, ts) VALUES (?,?,?,?,?)",
                (scope, str(scope_id), text, kind, time.time()),
            )
            return int(cur.lastrowid or 0)

    def list_memories(self, scope: str, scope_id: Any, limit: int = 50) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM memories WHERE scope=? AND scope_id=? ORDER BY ts DESC, id DESC LIMIT ?",
                (scope, str(scope_id), max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_all_memories(self, limit: int = 1000) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM memories ORDER BY scope, scope_id, ts DESC, id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def memories_asc(self, scope: str, scope_id: Any, limit: int = 200) -> List[Dict[str, Any]]:
        """Oldest-first slice of one scope, used by the compressor."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM memories WHERE scope=? AND scope_id=? ORDER BY ts ASC, id ASC LIMIT ?",
                (scope, str(scope_id), max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def replace_memories(
        self, scope: str, scope_id: Any, memory_ids: List[int], text: str, kind: str = "archive"
    ) -> int:
        """Delete ``memory_ids`` and insert ``text`` as one memory in the same scope."""
        ids = [int(mid) for mid in memory_ids if mid]
        text = (text or "").strip()
        if not text or not ids:
            return 0
        with self._conn() as conn:
            placeholders = ",".join("?" for _ in ids)
            conn.execute(f"DELETE FROM memories WHERE id IN ({placeholders})", ids)
            cur = conn.execute(
                "INSERT INTO memories(scope, scope_id, text, kind, ts) VALUES (?,?,?,?,?)",
                (scope, str(scope_id), text, kind, time.time()),
            )
            return int(cur.lastrowid or 0)

    def update_memory(self, memory_id: int, text: str) -> bool:
        text = (text or "").strip()
        if not text:
            return False
        with self._conn() as conn:
            cur = conn.execute("UPDATE memories SET text=? WHERE id=?", (text, int(memory_id)))
            return cur.rowcount > 0

    def latest_name(self, qq: Any) -> str:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT name FROM messages WHERE qq=? AND name<>'' ORDER BY ts DESC LIMIT 1",
                (str(qq),),
            ).fetchone()
        return str(row["name"]) if row and row["name"] else ""

    def delete_memory(self, memory_id: int) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM memories WHERE id=?", (int(memory_id),))

    def clear_memories(self, scope: str, scope_id: Any) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM memories WHERE scope=? AND scope_id=?", (scope, str(scope_id)))

    def all_memory_scopes(self, scope: str) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT scope_id, COUNT(*) AS n FROM memories WHERE scope=? GROUP BY scope_id ORDER BY n DESC",
                (scope,),
            ).fetchall()
        return [{"scope_id": str(r["scope_id"]), "count": int(r["n"])} for r in rows]

    # -- kv ---------------------------------------------------------------
    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._conn() as conn:
            row = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        if not row or row["v"] is None:
            return default
        try:
            return json.loads(row["v"])
        except Exception:  # noqa: BLE001
            return default

    def set_kv(self, key: str, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False)
        with self._conn() as conn:
            conn.execute("INSERT INTO kv(k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, payload))

    # -- favor -------------------------------------------------------------
    def get_favor(self, qq: Any) -> Optional[float]:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM favor WHERE qq=?", (str(qq),)).fetchone()
        return float(row["value"]) if row else None

    def set_favor(self, qq: Any, value: float) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO favor(qq, value, updated) VALUES (?,?,?) ON CONFLICT(qq) DO UPDATE SET value=excluded.value, updated=excluded.updated",
                (str(qq), float(value), time.time()),
            )

    def list_favors(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM favor ORDER BY updated DESC LIMIT ?", (max(1, int(limit)),)).fetchall()
        return [dict(r) for r in rows]

    def get_favor_daily(self, qq: Any, day: str) -> Dict[str, float]:
        with self._conn() as conn:
            row = conn.execute("SELECT gain, loss FROM favor_daily WHERE qq=? AND day=?", (str(qq), day)).fetchone()
        if not row:
            return {"gain": 0.0, "loss": 0.0}
        return {"gain": float(row["gain"] or 0.0), "loss": float(row["loss"] or 0.0)}

    def bump_favor_daily(self, qq: Any, day: str, gain: float = 0.0, loss: float = 0.0) -> Dict[str, float]:
        with self._conn() as conn:
            row = conn.execute("SELECT gain, loss FROM favor_daily WHERE qq=? AND day=?", (str(qq), day)).fetchone()
            now_gain = float(row["gain"] if row else 0.0) + max(0.0, float(gain))
            now_loss = float(row["loss"] if row else 0.0) + max(0.0, float(loss))
            conn.execute(
                "INSERT INTO favor_daily(qq, day, gain, loss) VALUES (?,?,?,?) "
                "ON CONFLICT(qq, day) DO UPDATE SET gain=excluded.gain, loss=excluded.loss",
                (str(qq), day, now_gain, now_loss),
            )
        return {"gain": now_gain, "loss": now_loss}

    # -- mail --------------------------------------------------------------
    def mail_seen(self, uid: str) -> bool:
        with self._conn() as conn:
            row = conn.execute("SELECT 1 FROM mail_seen WHERE uid=?", (uid,)).fetchone()
        return bool(row)

    def mark_mail_seen(self, uid: str) -> None:
        with self._conn() as conn:
            conn.execute("INSERT OR IGNORE INTO mail_seen(uid, ts) VALUES (?,?)", (uid, time.time()))

    def log_mail(self, uid: str, sender: str, subject: str, replied: bool = False) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO mail_log(uid, sender, subject, replied, ts) VALUES (?,?,?,?,?)",
                (uid, sender or "", subject or "", 1 if replied else 0, time.time()),
            )

    def count_mail(self, seconds: float) -> int:
        since = time.time() - float(seconds)
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM mail_log WHERE ts>=?", (since,)).fetchone()
        return int(row["n"]) if row else 0

    def latest_chat(self) -> Dict[str, Any]:
        """Most recently active chat, used as a fallback for manual reports."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT chat_type, chat_id, ts FROM messages ORDER BY ts DESC, id DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else {}

    def count_mail_since(self, ts: float) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM mail_log WHERE ts>=?", (float(ts),)).fetchone()
        return int(row["n"]) if row else 0

    def recent_mail(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM mail_log ORDER BY ts DESC LIMIT ?", (max(1, int(limit)),)).fetchall()
        return [dict(r) for r in rows]

    # -- mail bindings -----------------------------------------------------
    def get_mail_binding(self, email: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM mail_bindings WHERE email=?", (email or "",)).fetchone()
        return dict(row) if row else None

    def mail_binding_by_qq(self, qq: Any) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM mail_bindings WHERE qq=? AND status='verified' ORDER BY verified_ts DESC LIMIT 1",
                (str(qq or ""),),
            ).fetchone()
        return dict(row) if row else None

    def mail_binding_by_code(self, code: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM mail_bindings WHERE code=? AND status='pending' ORDER BY created_ts DESC LIMIT 1",
                (str(code or "").strip(),),
            ).fetchone()
        return dict(row) if row else None

    def upsert_mail_binding(self, email: str, qq: Any, code: str, status: str = "pending") -> None:
        now = time.time()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO mail_bindings(email, qq, code, status, created_ts, verified_ts) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(email) DO UPDATE SET qq=excluded.qq, code=excluded.code, status=excluded.status, "
                "created_ts=excluded.created_ts, verified_ts=excluded.verified_ts",
                (
                    email or "",
                    str(qq or ""),
                    code or "",
                    status,
                    now,
                    now if status == "verified" else 0.0,
                ),
            )

    def verify_mail_binding(self, email: str, qq: Any) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE mail_bindings SET status='verified', code='', verified_ts=? WHERE email=? AND qq=?",
                (time.time(), email or "", str(qq or "")),
            )

    def list_mail_bindings(self) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM mail_bindings ORDER BY status DESC, verified_ts DESC, created_ts DESC").fetchall()
        return [dict(r) for r in rows]

    def delete_mail_binding(self, email: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM mail_bindings WHERE email=?", (email or "",))

    # -- qzone -------------------------------------------------------------
    def log_qzone(self, content: str, tid: str = "") -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO qzone_log(content, tid, ts) VALUES (?,?,?)", (content or "", tid or "", time.time()))

    def count_qzone_today(self) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM qzone_log WHERE ts>=?", (_day_start(),)).fetchone()
        return int(row["n"]) if row else 0

    def last_qzone(self) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM qzone_log ORDER BY ts DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def recent_qzone(self, limit: int = 10) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM qzone_log ORDER BY ts DESC LIMIT ?", (max(1, int(limit)),)).fetchall()
        return [dict(r) for r in rows]

    # -- bilibili ----------------------------------------------------------
    def log_bili(self, action: str, bvid: str = "", detail: str = "") -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO bili_log(action, bvid, detail, ts) VALUES (?,?,?,?)",
                (action or "", bvid or "", detail or "", time.time()),
            )

    def count_bili_today(self, action: Optional[str] = None) -> int:
        with self._conn() as conn:
            if action:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM bili_log WHERE ts>=? AND action=?",
                    (_day_start(), action),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS n FROM bili_log WHERE ts>=?", (_day_start(),)).fetchone()
        return int(row["n"]) if row else 0

    def last_bili(self, action: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            if action:
                row = conn.execute("SELECT * FROM bili_log WHERE action=? ORDER BY ts DESC LIMIT 1", (action,)).fetchone()
            else:
                row = conn.execute("SELECT * FROM bili_log ORDER BY ts DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def recent_bili(self, limit: int = 15) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM bili_log ORDER BY ts DESC LIMIT ?", (max(1, int(limit)),)).fetchall()
        return [dict(r) for r in rows]

    # -- proactive ---------------------------------------------------------
    def log_proactive(self, group_id: Any) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO proactive_log(group_id, ts) VALUES (?,?)", (str(group_id), time.time()))

    def count_proactive(self, group_id: Any, seconds: float) -> int:
        since = time.time() - float(seconds)
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM proactive_log WHERE group_id=? AND ts>=?",
                (str(group_id), since),
            ).fetchone()
        return int(row["n"]) if row else 0

    def last_proactive(self, group_id: Any) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM proactive_log WHERE group_id=? ORDER BY ts DESC LIMIT 1",
                (str(group_id),),
            ).fetchone()
        return dict(row) if row else None

    def recent_proactive(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM proactive_log ORDER BY ts DESC LIMIT ?", (max(1, int(limit)),)).fetchall()
        return [dict(r) for r in rows]

    # -- maintenance -------------------------------------------------------
    def cleanup(self, keep_days: int) -> int:
        days = int(keep_days or 0)
        if days <= 0:
            return 0
        cutoff = time.time() - days * 86400
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM messages WHERE ts<?", (cutoff,))
            conn.execute("DELETE FROM mail_log WHERE ts<?", (cutoff,))
            conn.execute("DELETE FROM qzone_log WHERE ts<?", (cutoff,))
            conn.execute("DELETE FROM bili_log WHERE ts<?", (cutoff,))
            conn.execute("DELETE FROM proactive_log WHERE ts<?", (cutoff,))
            return int(cur.rowcount or 0)
