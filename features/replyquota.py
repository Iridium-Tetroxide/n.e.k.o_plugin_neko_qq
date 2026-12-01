"""Per-window reply quota (ten minutes / one hour / five hours / one day)."""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

WINDOWS: Tuple[Tuple[str, int, str], ...] = (
    ("ten_minutes", 600, "10 分钟"),
    ("hour", 3600, "1 小时"),
    ("five_hours", 18000, "5 小时"),
    ("day", 86400, "1 天"),
)

KV_RESETS = "quota_resets:reply"


class ReplyQuotaService:
    def __init__(self, plugin) -> None:
        self.plugin = plugin

    # -- config ------------------------------------------------------------
    def enabled(self) -> bool:
        return bool(self.plugin.cfg.get("reply_quota.enabled", False))

    def _limit(self, key: str) -> int:
        try:
            return int(self.plugin.cfg.get(f"reply_quota.{key}", 0) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _resets(self) -> Dict[str, float]:
        try:
            raw = self.plugin.sqlite.get_kv(KV_RESETS, {}) or {}
        except Exception:  # noqa: BLE001
            raw = {}
        if not isinstance(raw, dict):
            return {}
        out: Dict[str, float] = {}
        for key, value in raw.items():
            try:
                out[str(key)] = float(value)
            except Exception:  # noqa: BLE001
                continue
        return out

    # -- usage -------------------------------------------------------------
    def usage(self) -> List[Dict[str, Any]]:
        now = time.time()
        resets = self._resets()
        out: List[Dict[str, Any]] = []
        for key, seconds, label in WINDOWS:
            limit = self._limit(key)
            reset_at = float(resets.get(key, 0) or 0)
            since = max(now - seconds, reset_at)
            used = self.plugin.sqlite.count_reply_usage(since)
            left = max(0, limit - used) if limit > 0 else -1
            out.append(
                {
                    "key": key,
                    "label": label,
                    "limit": limit,
                    "used": used,
                    "left": left,
                    "paused": limit < 0,
                    "reset_at": reset_at,
                }
            )
        return out

    def blocked(self) -> Optional[str]:
        if not self.enabled():
            return None
        for item in self.usage():
            limit = int(item["limit"])
            if limit < 0:
                return "回复额度已暂停（额度设为 -1）"
            if limit > 0 and int(item["used"]) >= limit:
                return f"{item['label']}的回复额度用完了（{item['used']}/{limit}）"
        return None

    def allowed(self) -> Tuple[bool, str]:
        reason = self.blocked()
        return (reason is None, reason or "")

    def record(self, chat_type: str, chat_id: Any) -> None:
        if not self.enabled():
            return
        try:
            self.plugin.sqlite.log_reply_usage(chat_type, chat_id)
        except Exception:  # noqa: BLE001
            pass

    def reset(self, window: str = "") -> Dict[str, Any]:
        now = time.time()
        resets = self._resets()
        key = str(window or "").strip()
        if key in {w[0] for w in WINDOWS}:
            resets[key] = now
        else:
            resets = {w[0]: now for w in WINDOWS}
        self.plugin.sqlite.set_kv(KV_RESETS, resets)
        return {"ok": True, "window": key or "all", "usage": self.usage()}

    def status(self) -> Dict[str, Any]:
        allowed, reason = self.allowed()
        return {
            "enabled": self.enabled(),
            "blocked": not allowed,
            "reason": reason,
            "windows": self.usage(),
            "resets": self._resets(),
        }
