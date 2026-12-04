"""Mainline N.E.K.O. speaker-trust adapter.

The memory server exposes a read-only ``/internal/trust/profile`` endpoint
keyed by ``qq:<uin>``.  This module turns that diagnostic view into a small
effective score used by the reply strategy: trust is the primary signal,
favorability only shades the tone.  The endpoint deliberately has no score
field, so the score is derived from the documented default (0.5), the ledger
adjustment sum and a bounded activity bonus.  When the platform barrier is
still pending (or the pool is unavailable) the adapter abstains and keeps the
default instead of inventing a score.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

import aiohttp

DEFAULT_TRUST = 0.5
BAND_HIGH = 0.75
BAND_MEDIUM = 0.45
ACTIVITY_WEIGHT = 0.02
ACTIVITY_MAX_BONUS = 0.1


def trust_band(score: float) -> str:
    if score >= BAND_HIGH:
        return "high"
    if score >= BAND_MEDIUM:
        return "medium"
    return "low"


def band_label(band: str) -> str:
    return {"high": "高信任", "medium": "中信任", "low": "低信任"}.get(band, "未知")


def effective_trust(profile: Dict[str, Any]) -> Dict[str, Any]:
    """Derive a 0..1 trust summary from one mainline profile payload."""
    default = DEFAULT_TRUST
    try:
        adjustment = float(profile.get("adjustment_sum") or 0.0)
    except (TypeError, ValueError):
        adjustment = 0.0
    try:
        activity = max(0, int(profile.get("activity_count_sum") or 0))
    except (TypeError, ValueError):
        activity = 0
    bonus = min(ACTIVITY_MAX_BONUS, activity * ACTIVITY_WEIGHT)
    known = bool(profile.get("known"))
    pending = bool(profile.get("barrier_pending"))
    loaded = profile.get("loaded", True)
    if pending or loaded is False:
        score = default
        source = "pending" if pending else "unavailable"
    else:
        score = max(0.0, min(1.0, default + adjustment + bonus))
        source = "mainline" if known else "default"
    return {
        "score": round(score, 3),
        "band": trust_band(score),
        "band_label": band_label(trust_band(score)),
        "source": source,
        "known": known,
        "adjustment": round(adjustment, 3),
        "activity": activity,
    }


def _default_summary(reason: str) -> Dict[str, Any]:
    return {
        "score": DEFAULT_TRUST,
        "band": trust_band(DEFAULT_TRUST),
        "band_label": band_label(trust_band(DEFAULT_TRUST)),
        "source": reason,
        "known": False,
        "adjustment": 0.0,
        "activity": 0,
    }


class TrustService:
    def __init__(self, plugin):
        self.plugin = plugin
        self._cache: Dict[str, Dict[str, Any]] = {}

    # -- config ------------------------------------------------------------
    def enabled(self) -> bool:
        return bool(self.plugin.cfg.get("trust.enabled", True))

    def weight(self) -> float:
        try:
            return max(0.0, min(1.0, float(self.plugin.cfg.get("trust.weight", 0.7))))
        except (TypeError, ValueError):
            return 0.7

    def _ttl(self) -> float:
        try:
            return max(1.0, float(self.plugin.cfg.get("trust.cache_ttl", 30)))
        except (TypeError, ValueError):
            return 30.0

    def _api(self) -> str:
        return str(self.plugin.cfg.get("trust.api", "") or "http://127.0.0.1:48912/internal/trust/profile")

    # -- manual offset -----------------------------------------------------
    def _manual_key(self, qq: Any) -> str:
        return f"trust_manual:{qq}"

    def manual(self, qq: Any) -> float:
        """Local adjustment added on top of the mainline trust score."""
        if not qq:
            return 0.0
        try:
            return float(self.plugin.sqlite.get_kv(self._manual_key(str(qq)), 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _apply_manual(self, summary: Dict[str, Any], qq: Any) -> Dict[str, Any]:
        manual = self.manual(qq)
        summary["manual"] = round(manual, 3)
        if not manual:
            return summary
        base = float(summary.get("score") or DEFAULT_TRUST)
        score = max(0.0, min(1.0, base + manual))
        summary["base_score"] = round(base, 3)
        summary["score"] = round(score, 3)
        summary["band"] = trust_band(score)
        summary["band_label"] = band_label(summary["band"])
        source = str(summary.get("source") or "default")
        summary["source"] = source if source.endswith("+manual") else f"{source}+manual"
        return summary

    def _index(self) -> List[str]:
        raw = self.plugin.sqlite.get_kv("trust_manual_index", [])
        if not isinstance(raw, list):
            return []
        return [str(x) for x in raw if str(x).strip()]

    def _index_add(self, qq: str) -> None:
        items = self._index()
        if qq not in items:
            items.append(qq)
            self.plugin.sqlite.set_kv("trust_manual_index", items[-200:])

    def manual_rows(self) -> List[Dict[str, Any]]:
        rows = []
        for qq in self._index():
            manual = self.manual(qq)
            if not manual:
                continue
            cached = self.cached(qq)
            score = cached.get("score") if cached.get("source") != "uncached" else None
            rows.append({"qq": qq, "manual": round(manual, 3), "score": score, "band": cached.get("band_label")})
        return rows

    async def adjust(self, qq: Any, delta: float) -> Dict[str, Any]:
        """Add a manual offset for one QQ (clamped to a +/-1 range) and refresh."""
        account = str(qq or "").strip()
        if not account:
            raise ValueError("缺少 QQ 号")
        current = self.manual(account)
        try:
            wanted = float(delta)
        except (TypeError, ValueError):
            wanted = 0.0
        value = max(-1.0, min(1.0, round(current + wanted, 3)))
        self.plugin.sqlite.set_kv(self._manual_key(account), value)
        if value:
            self._index_add(account)
        return await self.fetch(account)

    # -- reads -------------------------------------------------------------
    async def fetch(self, qq: Any) -> Dict[str, Any]:
        if not qq:
            return _default_summary("no-account")
        if not self.enabled():
            return _default_summary("disabled")
        account = f"qq:{qq}"
        url = self._api()
        try:
            timeout = aiohttp.ClientTimeout(total=3)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, params={"account_id": account}) as resp:
                    if resp.status != 200:
                        return _default_summary(f"http-{resp.status}")
                    profile = await resp.json()
        except Exception:  # noqa: BLE001 - mainline absence must never break a reply
            return _default_summary("unreachable")
        summary = effective_trust(profile if isinstance(profile, dict) else {})
        summary = self._apply_manual(summary, qq)
        summary["account"] = account
        summary["ts"] = time.time()
        self._cache[str(qq)] = summary
        return summary

    def cached(self, qq: Any) -> Dict[str, Any]:
        row = self._cache.get(str(qq))
        if row and time.time() - float(row.get("ts") or 0) <= self._ttl():
            return dict(row)
        return _default_summary("uncached")

    def cached_all(self) -> Dict[str, Dict[str, Any]]:
        now = time.time()
        out: Dict[str, Dict[str, Any]] = {}
        for key, row in self._cache.items():
            if now - float(row.get("ts") or 0) <= self._ttl():
                out[key] = dict(row)
        return out

    async def get(self, qq: Any, *, force: bool = False) -> Dict[str, Any]:
        if not force:
            row = self._cache.get(str(qq))
            if row and time.time() - float(row.get("ts") or 0) <= self._ttl():
                return dict(row)
        return await self.fetch(qq)

    async def snapshot(self, qqs: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
        if qqs is None:
            qqs = [row.get("qq") for row in self.plugin.favor.list(50)]
        out = []
        for qq in qqs[:50]:
            if not qq:
                continue
            row = await self.fetch(qq)
            row["qq"] = str(qq)
            out.append(row)
        return out

    def prompt_line(self, trust: Optional[Dict[str, Any]]) -> str:
        if not trust or not self.enabled():
            return ""
        score = float(trust.get("score", DEFAULT_TRUST))
        band = str(trust.get("band") or trust_band(score))
        guidance = {
            "high": "你信任这个人：语气可以亲近、愿意多说两句，但仍要遵守行为准则和边界。",
            "medium": "你对这个人保持正常礼貌和友好，先观察，不急着亲近。",
            "low": "你对这个人信任不足：礼貌、简短、克制，不主动透露隐私，不承诺，不迎合亲密称呼。",
        }.get(band, "保持普通礼貌。")
        return (
            f"【主线信任度】当前对说话人的信任 {score:.2f}/1.00（{band_label(band)}）。\n"
            "【回复策略】信任度是主策略，优先于好感度；好感度只影响语气细节。"
            f"{guidance}"
        )
