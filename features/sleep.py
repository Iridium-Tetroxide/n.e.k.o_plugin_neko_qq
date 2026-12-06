"""Late-night private-chat sleep guard.

Reads the local message history (not a model guess) and measures how often a
private contact talks to the bot late at night. After several such nights the
bot sends one gentle private reminder and adds a prompt note so the current
reply also nudges the user to sleep.
"""
from __future__ import annotations

import time
from typing import Any, Dict

DEFAULT_REMINDER = "（已经这个点了，先睡吧。明天醒了再来找我，我也在。）"


class SleepGuard:
    def __init__(self, plugin):
        self.plugin = plugin
        self._cache: Dict[str, Any] = {}
        self._cache_ts: Dict[str, float] = {}

    def cfg(self) -> Dict[str, Any]:
        raw = self.plugin.cfg.get("sleep_guard", {}) or {}
        return raw if isinstance(raw, dict) else {}

    def enabled(self) -> bool:
        return bool(self.cfg().get("enabled", True))

    def _int(self, key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(self.cfg().get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    def start_hour(self) -> int:
        return self._int("start_hour", 23, 0, 23)

    def end_hour(self) -> int:
        return self._int("end_hour", 6, 0, 24)

    def in_window(self, now: float | None = None) -> bool:
        hour = time.localtime(now if now is not None else time.time()).tm_hour
        start, end = self.start_hour(), self.end_hour()
        if start == end:
            return True
        if start > end:
            return hour >= start or hour < end
        return start <= hour < end

    def stats(self, qq: Any, force: bool = False) -> Dict[str, Any]:
        key = str(qq)
        now = time.time()
        if not force and key in self._cache and now - self._cache_ts.get(key, 0) < 60:
            return self._cache[key]
        try:
            data = self.plugin.sqlite.late_night_stats(
                qq,
                start_hour=self.start_hour(),
                end_hour=self.end_hour(),
                days=self._int("history_days", 14, 1, 90),
            )
        except Exception as exc:  # noqa: BLE001 - guard must never break replies
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: sleep stats failed: %s", exc)
            data = {"qq": key, "nights": 0, "messages": 0, "longest_minutes": 0.0}
        self._cache[key] = data
        self._cache_ts[key] = now
        return data

    def qualifies(self, stats: Dict[str, Any], now: float | None = None) -> bool:
        if not self.enabled() or not self.in_window(now):
            return False
        nights = int(stats.get("nights") or 0)
        messages = int(stats.get("messages") or 0)
        return nights >= self._int("min_nights", 3, 1, 90) and messages >= self._int(
            "min_messages", 12, 1, 1000
        )

    def _cooldown(self) -> float:
        try:
            return max(0.0, float(self.cfg().get("cooldown_hours", 12))) * 3600
        except (TypeError, ValueError):
            return 12 * 3600

    def cooldown_left(self, qq: Any) -> float:
        try:
            last = float(self.plugin.sqlite.get_kv(f"sleep_reminder:{qq}", 0) or 0)
        except (TypeError, ValueError):
            last = 0.0
        return max(0.0, self._cooldown() - (time.time() - last))

    def reminder_text(self) -> str:
        value = str(self.cfg().get("reminder", "") or "").strip()
        return value or DEFAULT_REMINDER

    async def maybe_remind(self, qq: Any) -> bool:
        if not qq or not self.enabled() or not self.in_window():
            return False
        stats = self.stats(qq)
        if not self.qualifies(stats):
            return False
        if self.cooldown_left(qq) > 0:
            return False
        text = self.reminder_text()
        if getattr(self.plugin.bot, "_simulating", False):
            # 演练模式：只记录将要发送的提醒，不真的发 QQ 消息，也不占用冷却。
            self.plugin.bot.last_sleep_reminder = text
            return True
        try:
            await self.plugin.onebot.send_private(qq, text)
        except Exception as exc:  # noqa: BLE001
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: sleep reminder send failed: %s", exc)
            return False
        self.plugin.sqlite.set_kv(f"sleep_reminder:{qq}", time.time())
        return True

    def prompt_note(self, qq: Any) -> str:
        if not qq or not self.enabled() or not self.in_window():
            return ""
        stats = self.stats(qq)
        if not self.qualifies(stats):
            return ""
        nights = int(stats.get("nights") or 0)
        days = int(stats.get("days") or 14)
        minutes = float(stats.get("longest_minutes") or 0)
        return (
            "【深夜作息提醒】现在是深夜，对方过去 "
            f"{days} 天有 {nights} 个深夜私聊"
            + (f"（最长一晚聊了约 {int(minutes)} 分钟）" if minutes >= 10 else "")
            + "。请在回复里先温和地提醒他睡觉，不要继续拉长话题；可以说明明天再聊。"
        )

    def status(self, qq: Any) -> Dict[str, Any]:
        stats = self.stats(qq, force=True)
        return {
            "qq": str(qq),
            "in_window": self.in_window(),
            "window": [self.start_hour(), self.end_hour()],
            "qualifies": self.qualifies(stats),
            "cooldown_left": round(self.cooldown_left(qq), 1),
            "stats": stats,
            "reminder": self.reminder_text(),
        }
