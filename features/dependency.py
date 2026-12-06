"""Dependency (依赖度) tracking: per QQ, model-decided, uncapped upward.

The reply model ends its answer with a hidden
``<dependency>+2:理由</dependency>`` tag. The plugin strips it, caps each
single increase/decrease, records a reason for every non-zero change, and
notifies the owner once the score crosses the configured thresholds. Scores
are never queryable from QQ; only the settings UI can read or edit them.
"""
from __future__ import annotations

import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from ..core.util import clamp, strip_favor_tags

DEPENDENCY_TAG_RE = re.compile(
    r"<dependency>\s*([+-]?\d+(?:\.\d+)?)\s*(?:[:：|]\s*([^<]*))?\s*</dependency>",
    re.IGNORECASE,
)
_LOOSE_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*(?:[:：|]\s*([^<\n]*))?")


def extract_dependency(text: str) -> Tuple[str, Optional[float], str]:
    """Remove the hidden dependency tag; return ``(clean_text, delta, reason)``."""
    raw = text or ""
    delta: Optional[float] = None
    reason = ""
    match = DEPENDENCY_TAG_RE.search(raw)
    if match:
        try:
            delta = float(match.group(1))
        except (TypeError, ValueError):
            delta = None
        reason = str(match.group(2) or "").strip()
    else:
        for line in raw.splitlines():
            low = line.lower()
            if "dependency" not in low:
                continue
            if not (line.lstrip().startswith(("<", "＜")) or "</" in low):
                continue
            found = _LOOSE_RE.search(line)
            if not found:
                continue
            try:
                delta = float(found.group(1))
            except ValueError:
                delta = None
            reason = str(found.group(2) or "").strip(" <>／/")
            break
    cleaned = DEPENDENCY_TAG_RE.sub("", raw)
    if delta is None and cleaned == raw:
        # Loose fallback: drop any tag-like line that mentioned dependency.
        lines = [
            line
            for line in raw.splitlines()
            if not ("dependency" in line.lower() and line.lstrip().startswith(("<", "＜")))
        ]
        cleaned = "\n".join(lines)
    return strip_favor_tags(cleaned), delta, reason


class DependencyService:
    INDEX_KEY = "dependency_index"

    def __init__(self, plugin):
        self.plugin = plugin

    # -- config ------------------------------------------------------------
    def _num(self, key: str, default: float) -> float:
        try:
            return float(self.plugin.cfg.get(f"dependency.{key}", default))
        except (TypeError, ValueError):
            return float(default)

    def enabled(self) -> bool:
        return bool(self.plugin.cfg.get("dependency.enabled", True))

    def thresholds(self) -> Tuple[float, float]:
        over = max(1.0, self._num("over_threshold", 100))
        severe = max(over + 1.0, self._num("severe_threshold", 300))
        return over, severe

    # -- storage -----------------------------------------------------------
    def _key(self, qq: Any) -> str:
        return f"dependency:{qq}"

    def _raw(self, qq: Any) -> Dict[str, Any]:
        raw = self.plugin.sqlite.get_kv(self._key(qq), None)
        if not isinstance(raw, dict):
            return {"score": 0.0, "pending": False, "updated": 0.0, "name": ""}
        raw.setdefault("score", 0.0)
        raw.setdefault("pending", False)
        raw.setdefault("updated", 0.0)
        raw.setdefault("name", "")
        return raw

    def get(self, qq: Any) -> float:
        if not qq:
            return 0.0
        try:
            return max(0.0, float(self._raw(qq).get("score", 0.0)))
        except (TypeError, ValueError):
            return 0.0

    def _index_add(self, qq: str) -> None:
        index = self.plugin.sqlite.get_kv(self.INDEX_KEY, [])
        if not isinstance(index, list):
            index = []
        if qq not in index:
            index.append(qq)
            self.plugin.sqlite.set_kv(self.INDEX_KEY, index[-500:])

    def _save(self, qq: Any, data: Dict[str, Any]) -> None:
        self.plugin.sqlite.set_kv(self._key(qq), data)
        self._index_add(str(qq))

    def locks(self) -> Dict[str, Any]:
        raw = self.plugin.sqlite.get_kv("dependency_locks", {})
        return raw if isinstance(raw, dict) else {}

    def is_locked(self, qq: Any) -> bool:
        return str(qq) in self.locks()

    def set_locked(self, qq: Any, locked: bool) -> bool:
        qq = str(qq or "").strip()
        if not qq:
            return False
        locks = self.locks()
        if locked:
            locks[qq] = True
        else:
            locks.pop(qq, None)
        self.plugin.sqlite.set_kv("dependency_locks", locks)
        return bool(locked)

    def set(self, qq: Any, value: float) -> float:
        score = max(0.0, float(value))
        data = self._raw(qq)
        before = float(data.get("score", 0.0))
        data.update({"score": round(score, 2), "updated": time.time()})
        over, severe = self.thresholds()
        if before < severe <= score:
            data["pending"] = True
        elif score < severe:
            data["pending"] = False
        self._save(qq, data)
        return score

    def add(self, qq: Any, delta: float) -> float:
        return self.set(qq, self.get(qq) + float(delta))

    def set_manual(self, qq: Any, value: float) -> float:
        """Manual UI edit: change the score only, never queue a model warning."""
        score = max(0.0, float(value))
        data = self._raw(qq)
        before = float(data.get("score", 0.0))
        data["score"] = round(score, 2)
        data["updated"] = time.time()
        # A hand edit is not a detected dependence event: clear any pending
        # severe-injection flag so the next chat message is not ambushed.
        data["pending"] = False
        self._save(qq, data)
        if abs(score - before) >= 0.01:
            self._append_entry(qq, score - before, "手动调整", "manual", "")
        return score

    async def manual_adjust(
        self,
        qq: Any,
        delta: float,
        report: bool = False,
        remind: bool = False,
    ) -> Dict[str, Any]:
        """Apply a UI-driven change, optionally reporting/queuing one reminder.

        Crossings are evaluated against the score before the edit so a single
        edit that jumps over both thresholds is only reported and reminded once.
        """
        result: Dict[str, Any] = {
            "before": self.get(qq),
            "after": self.get(qq),
            "applied": 0.0,
            "crossed": [],
            "reported": False,
            "reminded": False,
        }
        if not qq:
            result["reason"] = "missing-qq"
            return result
        before = float(result["before"])
        after = max(0.0, before + float(delta))
        applied = round(after - before, 2)
        if abs(applied) < 0.01:
            result["reason"] = "no-change"
            return result
        over, severe = self.thresholds()
        crossed: List[str] = []
        if before < over <= after:
            crossed.append("over")
        if before < severe <= after:
            crossed.append("severe")
        data = self._raw(qq)
        data["score"] = round(after, 2)
        data["updated"] = time.time()
        # A manual edit never inherits an old warning flag. It queues a new
        # warning only when the operator explicitly asked for it.
        data["pending"] = bool(remind and crossed)
        self._save(qq, data)
        self._append_entry(qq, applied, "手动调整", "manual", "")
        result.update({"after": after, "applied": applied, "crossed": crossed, "reminded": bool(remind and crossed)})
        if report and crossed:
            kind = "warning" if "severe" in crossed else "reminder"
            threshold = severe if kind == "warning" else over
            await self._notify_owner(kind, qq, str(data.get("name") or ""), after, threshold)
            result["reported"] = True
        return result

    async def add_direct(
        self,
        qq: Any,
        amount: float,
        reason: str,
        name: str = "",
        chat_type: str = "",
        chat_id: Any = "",
    ) -> Dict[str, Any]:
        """Add an uncapped, plugin-decided increment (e.g. emotional dependence)."""
        result: Dict[str, Any] = {"applied": 0.0, "before": self.get(qq), "after": self.get(qq), "reason": ""}
        if not qq or not self.enabled():
            result["reason"] = "disabled"
            return result
        if self.is_locked(qq):
            result["reason"] = "locked"
            return result
        try:
            delta = max(0.0, float(amount))
        except (TypeError, ValueError):
            result["reason"] = "invalid"
            return result
        if delta < 0.01:
            result["reason"] = "no-change"
            return result
        data = self._raw(qq)
        before = float(data.get("score", 0.0))
        after = before + delta
        over, severe = self.thresholds()
        data.update(
            {
                "score": round(after, 2),
                "updated": time.time(),
                "name": str(name or data.get("name", "")),
            }
        )
        if before < severe <= after:
            data["pending"] = True
        elif after < severe:
            data["pending"] = False
        self._save(qq, data)
        self._append_entry(qq, delta, str(reason or "情感依赖倾向"), chat_type, chat_id)
        result.update({"applied": round(delta, 2), "before": before, "after": after, "reason": "ok"})
        if before < over <= after < severe:
            await self._notify_owner("reminder", qq, name, after, over)
        elif before < severe <= after:
            await self._notify_owner("warning", qq, name, after, severe)
        return result

    # -- entries -----------------------------------------------------------
    def entries(self, qq: Any) -> List[Dict[str, Any]]:
        rows = self.plugin.sqlite.get_kv(f"dependency_log:{qq}", [])
        return rows if isinstance(rows, list) else []

    def _append_entry(self, qq: Any, delta: float, reason: str, chat_type: str, chat_id: Any) -> None:
        rows = self.entries(qq)
        rows.insert(
            0,
            {
                "ts": time.time(),
                "delta": round(float(delta), 2),
                "reason": reason or "未说明理由",
                "chat_type": chat_type,
                "chat_id": str(chat_id),
            },
        )
        self.plugin.sqlite.set_kv(f"dependency_log:{qq}", rows[:40])

    # -- bot-driven changes ------------------------------------------------
    async def observe(
        self,
        qq: Any,
        name: str,
        raw_delta: Any,
        reason: str,
        chat_type: str,
        chat_id: Any,
    ) -> Dict[str, Any]:
        result: Dict[str, Any] = {"applied": 0.0, "before": self.get(qq), "after": self.get(qq), "reason": ""}
        if not qq or not self.enabled():
            result["reason"] = "disabled"
            return result
        if self.is_locked(qq):
            result["reason"] = "locked"
            return result
        try:
            delta = float(raw_delta)
        except (TypeError, ValueError):
            result["reason"] = "invalid"
            return result
        max_up = self._num("max_step", 5)
        max_down = self._num("max_dec_step", 5)
        if max_up == 0:
            max_up = 5.0
        if max_down == 0:
            max_down = 5.0
        delta = clamp(delta, -max_down, max_up)
        if abs(delta) < 0.01:
            result["reason"] = "no-change"
            return result
        data = self._raw(qq)
        before = float(data.get("score", 0.0))
        after = max(0.0, before + delta)
        applied = round(after - before, 2)
        if abs(applied) < 0.01:
            result["reason"] = "range-limit"
            return result
        over, severe = self.thresholds()
        data.update(
            {
                "score": round(after, 2),
                "updated": time.time(),
                "name": str(name or data.get("name", "")),
            }
        )
        if before < severe <= after:
            data["pending"] = True
        elif after < severe:
            data["pending"] = False
        self._save(qq, data)
        self._append_entry(qq, applied, str(reason or "").strip(), chat_type, chat_id)
        result.update({"applied": applied, "before": before, "after": after, "reason": "ok"})
        if before < over <= after < severe:
            await self._notify_owner(
                "reminder",
                qq,
                name,
                after,
                over,
            )
        elif before < severe <= after:
            await self._notify_owner(
                "warning",
                qq,
                name,
                after,
                severe,
            )
        return result

    # -- severe injection --------------------------------------------------
    def pending_note(self, qq: Any) -> str:
        if not qq or not self.enabled():
            return ""
        data = self._raw(qq)
        if not data.get("pending"):
            return ""
        return (
            "【严重依赖提醒（仅你知道，不要直接说出“依赖度”或后台数值）】"
            "这个用户已经过度依赖你：出现频繁找你、把重要情绪和决定都交给你、"
            "因为你减少现实社交或作息的情况。这一条回复要自然地提醒对方："
            "多和现实里的朋友、家人相处，把生活放在前面；你只是陪在身边的 AI，"
            "不能替代真实的人际关系。语气温柔、简短，不要说教，也不要重复上一次的提醒。"
        )

    def clear_pending(self, qq: Any) -> None:
        if not qq:
            return
        data = self._raw(qq)
        if data.get("pending"):
            data["pending"] = False
            self._save(qq, data)

    # -- owner notifications ----------------------------------------------
    def _owner(self) -> str:
        return str(self.plugin.cfg.get("access.owner_qq", "") or "").strip()

    def _email_target(self) -> str:
        owner = self._owner()
        if not owner:
            return ""
        try:
            row = self.plugin.sqlite.mail_binding_by_qq(owner)
            if row and row.get("email"):
                return str(row["email"])
        except Exception:  # noqa: BLE001
            return ""
        return ""

    async def _notify_owner(self, kind: str, qq: Any, name: str, score: float, threshold: float) -> None:
        owner = self._owner()
        if not owner:
            return
        who = f"{name}（{qq}）" if name else str(qq)
        if kind == "warning":
            title = "【严重依赖警告】"
            body = (
                f"{who} 的依赖度已达到 {score:.0f}，超过严重依赖阈值 {threshold:.0f}。\n"
                "下一次 TA 发消息时，聊天模型会收到提醒并在回复里劝 TA 多关注现实生活。"
            )
        else:
            title = "【过度依赖提醒】"
            body = (
                f"{who} 的依赖度已达到 {score:.0f}，超过过度依赖阈值 {threshold:.0f}。\n"
                "可以留意一下 TA 的使用频率和情绪状态。"
            )
        text = title + "\n" + body
        channel = str(self.plugin.cfg.get("dependency.channel", "private") or "private")
        if channel == "random":
            channel = random.choice(["private", "email"])
        sent_any = False
        if channel in ("private", "both"):
            try:
                result = await self.plugin.onebot.send_private(owner, text)
                sent_any = bool(result and result.get("ok"))
            except Exception as exc:  # noqa: BLE001
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: dependency notify failed: %s", exc)
        if channel in ("email", "both"):
            target = self._email_target()
            if target:
                try:
                    await self.plugin.mail.send_report(target, title.strip("【】"), body)
                    sent_any = True
                except Exception as exc:  # noqa: BLE001
                    if self.plugin.logger:
                        self.plugin.logger.warning("neko_qq: dependency email failed: %s", exc)
        if not sent_any and self.plugin.logger:
            self.plugin.logger.info("neko_qq: dependency %s for %s not delivered (%s)", kind, qq, channel)

    # -- UI ----------------------------------------------------------------
    def list(self, limit: int = 80) -> List[Dict[str, Any]]:
        index = self.plugin.sqlite.get_kv(self.INDEX_KEY, [])
        if not isinstance(index, list):
            index = []
        over, severe = self.thresholds()
        rows: List[Dict[str, Any]] = []
        for qq in reversed(index[-int(limit) :]):
            data = self._raw(qq)
            score = float(data.get("score", 0.0))
            band = "严重依赖" if score >= severe else ("过度依赖" if score >= over else "正常")
            rows.append(
                {
                    "qq": str(qq),
                    "name": str(data.get("name", "") or self.plugin.sqlite.latest_name(qq) or ""),
                    "score": round(score, 1),
                    "band": band,
                    "pending": bool(data.get("pending")),
                    "locked": self.is_locked(qq),
                    "updated": float(data.get("updated", 0.0)),
                    "entries": self.entries(qq)[:40],
                }
            )
        rows.sort(key=lambda row: row["updated"], reverse=True)
        return rows
