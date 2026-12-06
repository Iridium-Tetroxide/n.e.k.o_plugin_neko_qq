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


DEFAULT_TRUST = 0.5
OWNER_TRUST = 1.0
BAND_HIGH = 0.75
BAND_MEDIUM = 0.45
ACTIVITY_WEIGHT = 0.001
ACTIVITY_MAX_BONUS = 0.02
ADJUSTMENT_LIMIT = 0.30


def trust_band(score: float) -> str:
    if score >= BAND_HIGH:
        return "high"
    if score >= BAND_MEDIUM:
        return "medium"
    return "low"


def band_label(band: str) -> str:
    return {"high": "高信任", "medium": "中信任", "low": "低信任"}.get(band, "未知")


def effective_trust(
    profile: Dict[str, Any],
    adjustment_limit: float = ADJUSTMENT_LIMIT,
    activity_weight: float = ACTIVITY_WEIGHT,
    activity_max_bonus: float = ACTIVITY_MAX_BONUS,
) -> Dict[str, Any]:
    """Derive a 0..1 trust summary from one mainline profile payload."""
    default = DEFAULT_TRUST
    permission = str(profile.get("permission") or profile.get("trust_level") or "").lower()
    if bool(profile.get("is_owner")) or permission in ("owner", "admin"):
        default = OWNER_TRUST
    elif permission in ("trusted", "trust", "friend"):
        default = 0.8
    elif permission in ("none", "blocked", "banned"):
        default = 0.3
    try:
        adjustment = float(profile.get("adjustment_sum") or 0.0)
    except (TypeError, ValueError):
        adjustment = 0.0
    try:
        activity = max(0, int(profile.get("activity_count_sum") or 0))
    except (TypeError, ValueError):
        activity = 0
    # Mainline exactly: clamp(adjustment, +/-0.30) + min(0.02, min(cap, activity) * 0.001).
    adjustment = max(-float(adjustment_limit), min(float(adjustment_limit), adjustment))
    counted = min(20, max(0, activity))
    bonus = min(float(activity_max_bonus), counted * float(activity_weight))
    known = bool(profile.get("known"))
    pending = bool(profile.get("barrier_pending"))
    loaded = profile.get("loaded", True)
    if pending or loaded is False:
        score = default
        source = "default" if pending else "unavailable"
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
        self._failure_until: Dict[str, float] = {}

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

    def _register_api(self) -> str:
        return str(
            self.plugin.cfg.get("trust.register_api", "")
            or "http://127.0.0.1:48912/internal/identity/accounts/ensure"
        )

    def owner_qq(self) -> str:
        return str(self.plugin.cfg.get("access.owner_qq", "") or "").strip()

    def is_owner(self, qq: Any) -> bool:
        owner = self.owner_qq()
        return bool(owner) and str(qq or "").strip() == owner

    def is_registered(self, qq: Any) -> bool:
        return any(
            str(item.get("qq")) == str(qq or "") and bool(item.get("registered", True))
            for item in self._registry()
        )

    def registry_default(self, qq: Any) -> Dict[str, Any]:
        summary = _default_summary("registry")
        summary["known"] = True
        summary = self._apply_manual(summary, qq)
        summary["account"] = f"qq:{qq}"
        summary["ts"] = time.time()
        return summary

    # -- local registry ----------------------------------------------------
    def _registry(self) -> List[Dict[str, Any]]:
        raw = self.plugin.sqlite.get_kv("trust_accounts", [])
        if not isinstance(raw, list):
            return []
        out = []
        for item in raw:
            if isinstance(item, dict) and item.get("qq"):
                out.append(item)
        return out

    def _registry_upsert(self, qq: Any, name: str = "", owner: bool = False, registered: bool = True) -> None:
        account = str(qq or "").strip()
        if not account:
            return
        rows = self._registry()
        found = None
        for item in rows:
            if str(item.get("qq")) == account:
                found = item
                break
        if found is None:
            found = {"qq": account, "created": time.time()}
            rows.append(found)
        if name:
            found["name"] = str(name)[:80]
        found["owner"] = bool(owner)
        found["registered"] = bool(registered)
        found["last_seen"] = time.time()
        rows = rows[-200:]
        self.plugin.sqlite.set_kv("trust_accounts", rows)

    def _owner_summary(self, qq: Any) -> Dict[str, Any]:
        summary = {
            "score": OWNER_TRUST,
            "band": "high",
            "band_label": band_label("high"),
            "source": "owner",
            "known": True,
            "adjustment": 0.0,
            "activity": 0,
            "owner": True,
            "account": f"qq:{qq}",
            "ts": time.time(),
        }
        return self._apply_manual(summary, qq)

    async def _profile(self, qq: Any) -> Optional[Dict[str, Any]]:
        import aiohttp
        account = f"qq:{qq}"
        try:
            timeout = aiohttp.ClientTimeout(total=3)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(self._api(), params={"account_id": account}) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.json()
                    return data if isinstance(data, dict) else None
        except Exception:  # noqa: BLE001 - mainline absence must never break a reply
            return None

    async def _register(self, qq: Any, name: str, owner: bool) -> bool:
        import aiohttp
        payload = {"account_id": f"qq:{qq}"}
        try:
            timeout = aiohttp.ClientTimeout(total=4)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(self._register_api(), json=payload) as resp:
                    return 200 <= resp.status < 300
        except Exception:  # noqa: BLE001
            return False

    async def _waive(self) -> bool:
        import aiohttp
        """Clear the legacy QQ trust barrier once so the mainline algorithm resolves."""
        if not bool(self.plugin.cfg.get("trust.waive_barrier", False)):
            return False
        if self.plugin.sqlite.get_kv("trust_barrier_waived", False):
            return True
        url = str(self.plugin.cfg.get("trust.waive_api", "") or "http://127.0.0.1:48912/internal/trust/waive_legacy_barrier")
        try:
            timeout = aiohttp.ClientTimeout(total=4)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json={"platform": "qq"}) as resp:
                    if 200 <= resp.status < 300:
                        self.plugin.sqlite.set_kv("trust_barrier_waived", True)
                        return True
        except Exception:  # noqa: BLE001
            return False
        return False

    async def _register_and_refresh(self, qq: Any, name: str) -> None:
        """Best-effort mainline registration; never raises into the message loop."""
        try:
            profile = await self._profile(qq)
            pending = not profile or not profile.get("known") or profile.get("barrier_pending")
            if pending:
                await self._register(qq, name, False)
                profile = await self._profile(qq)
            if not profile:
                return
            summary = effective_trust(profile, *self._algo())
            summary = self._apply_manual(summary, qq)
            summary["account"] = f"qq:{qq}"
            summary["ts"] = time.time()
            self._cache[str(qq)] = summary
            self._registry_upsert(qq, name, False)
            try:
                self.plugin.favor.enforce_cap(qq)
            except Exception:  # noqa: BLE001 - cap enforcement is best effort
                pass
        except Exception:  # noqa: BLE001
            if getattr(self.plugin, "logger", None):
                self.plugin.logger.warning("neko_qq: trust register failed for %s", qq, exc_info=True)

    async def activate(self, qq: Any, name: str = "") -> Dict[str, Any]:
        """Ensure an account has a visible trust record on first contact.

        The record is local immediately (owner full / others default), while
        mainline registration and profile refresh happen in the background so
        the first reply is not delayed by the trust service.
        """
        account = str(qq or "").strip()
        if not account or not self.enabled():
            return _default_summary("disabled")
        if self.is_owner(account):
            summary = self._owner_summary(account)
            summary["account"] = f"qq:{account}"
            self._cache[account] = summary
            self._registry_upsert(account, name or account, True, registered=True)
            return dict(summary)
        cached = self.cached(account)
        if cached.get("known"):
            self._registry_upsert(account, name, False)
            return cached
        if self.is_registered(account):
            # Already ensured before: show the registry default immediately and
            # do not hit the mainline again on every TTL expiry.
            summary = self.registry_default(account)
            summary["account"] = f"qq:{account}"
            summary["ts"] = time.time()
            self._cache[account] = summary
            return dict(summary)
        registered = await self._register(account, name, False)
        profile = await self._profile(account)
        if profile:
            summary = effective_trust(profile, *self._algo())
            summary = self._apply_manual(summary, account)
            summary["account"] = f"qq:{account}"
            summary["ts"] = time.time()
            self._cache[account] = summary
            self._registry_upsert(account, name, False, registered=True)
            try:
                self.plugin.favor.enforce_cap(account)
            except Exception:  # noqa: BLE001
                pass
            return dict(summary)
        summary = _default_summary("默认 0.50（新账号，等待主线登记）")
        summary["account"] = f"qq:{account}"
        summary["ts"] = time.time()
        summary = self._apply_manual(summary, account)
        self._cache[account] = summary
        self._registry_upsert(account, name, False, registered=bool(registered))
        return dict(summary)

    def accounts(self) -> List[Dict[str, Any]]:
        rows = []
        for item in self._registry():
            account = str(item.get("qq"))
            if not account:
                continue
            if self.is_owner(account):
                cached = self.cached(account)
                summary = cached if cached.get("source") == "owner" else self._owner_summary(account)
            else:
                summary = self.cached(account)
                if summary.get("source") == "uncached":
                    summary = _default_summary("默认 0.50（未读取）")
            rows.append({
                "qq": account,
                "name": item.get("name") or "",
                "owner": bool(item.get("owner")),
                "score": summary.get("score"),
                "band": summary.get("band_label"),
                "source": summary.get("source"),
                "manual": summary.get("manual", 0),
                "known": bool(summary.get("known")),
            })
        rows.sort(key=lambda r: (not r["owner"], -(float(r["score"] or 0))))
        return rows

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
        limit = float(self.plugin.cfg.get("trust.adjustment_limit", ADJUSTMENT_LIMIT) or ADJUSTMENT_LIMIT)
        limit = max(0.0, min(1.0, limit))
        value = max(-limit, min(limit, round(current + wanted, 3)))
        self.plugin.sqlite.set_kv(self._manual_key(account), value)
        if value:
            self._index_add(account)
        return await self.fetch(account)

    # -- reads -------------------------------------------------------------
    def _algo(self):
        return (
            float(self.plugin.cfg.get("trust.adjustment_limit", ADJUSTMENT_LIMIT) or ADJUSTMENT_LIMIT),
            float(self.plugin.cfg.get("trust.activity_weight", ACTIVITY_WEIGHT) or ACTIVITY_WEIGHT),
            float(self.plugin.cfg.get("trust.activity_max_bonus", ACTIVITY_MAX_BONUS) or ACTIVITY_MAX_BONUS),
        )

    async def fetch(self, qq: Any) -> Dict[str, Any]:
        if not qq:
            return _default_summary("no-account")
        if not self.enabled():
            return _default_summary("disabled")
        account = str(qq)
        if self._failure_until.get(account, 0) > time.time():
            row = self._cache.get(account)
            return dict(row) if row else _default_summary("unreachable")
        if self.is_owner(account):
            summary = self._owner_summary(account)
            summary["account"] = f"qq:{account}"
            self._cache[account] = summary
            self._registry_upsert(account, account, True)
            return dict(summary)
        profile = await self._profile(account)
        if profile and profile.get("barrier_pending"):
            if await self._waive():
                profile = await self._profile(account)
        if profile is None:
            summary = _default_summary("unreachable")
            self._failure_until[account] = time.time() + 300
        else:
            summary = effective_trust(profile, *self._algo())
            self._failure_until.pop(account, None)
        summary = self._apply_manual(summary, qq)
        summary["account"] = f"qq:{account}"
        summary["ts"] = time.time()
        self._cache[account] = summary
        return summary

    def cached(self, qq: Any) -> Dict[str, Any]:
        row = self._cache.get(str(qq))
        if row and time.time() - float(row.get("ts") or 0) <= self._ttl():
            return dict(row)
        summary = _default_summary("uncached")
        summary = self._apply_manual(summary, qq)
        summary["account"] = f"qq:{qq}"
        return summary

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
            qqs += [row.get("qq") for row in self._registry()]
        seen = set()
        out = []
        for qq in qqs[:60]:
            account = str(qq or "").strip()
            if not account or account in seen:
                continue
            seen.add(account)
            row = await self.get(account)
            row["qq"] = account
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
        source = str(trust.get("source") or "default")
        if source.startswith("owner") or trust.get("owner"):
            return (
                "【主线信任度】主人，信任 1.00/1.00（完全信任）。\n"
                "【回复策略】信任度是主策略，优先于好感度；好感度只影响语气细节。"
                "你可以亲近、愿意多说两句，但仍要遵守行为准则和边界。"
            )
        from_mainline = source.startswith("mainline")
        title = "主线信任度" if from_mainline else "信任度（本地兜底）"
        note = "" if from_mainline else "（未能从主线读取，按默认信任处理，不要假装知道对方的真实信任等级）"
        return (
            f"【{title}】当前对说话人的信任 {score:.2f}/1.00（{band_label(band)}）{note}。\n"
            "【回复策略】信任度是主策略，优先于好感度；好感度只影响语气细节。"
            f"{guidance}"
        )
