"""Mood (global, decaying) and favorability (per QQ number).

Mood still reacts to keyword heuristics, while favorability is left to the bot:
the reply model ends its answer with a hidden ``<favor>+2</favor>`` tag, the
plugin strips it, makes higher favor harder to raise, and caps how much one
person can gain or lose per day.
"""
from __future__ import annotations

import math
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from ..core.util import clamp, strip_favor_tags

FAVOR_TAG_RE = re.compile(r"<favor>\s*([+-]?\d+(?:\.\d+)?)\s*</favor>", re.IGNORECASE)
_FAVOR_LINE_RE = re.compile(r"[+-]?\d+(?:\.\d+)?")


def extract_favor_delta(text: str) -> Tuple[str, Optional[float]]:
    """Remove the hidden favor tag from a reply and return its numeric value.

    Models occasionally mangle the opening tag (``< favor>``, ``<|favor>``,
    ``<վարor>``, ``<особо>``), so fall back to the first signed number on any
    tag-like line that mentions ``favor``.
    """
    raw = text or ""
    delta: Optional[float] = None
    match = FAVOR_TAG_RE.search(raw)
    if match:
        try:
            delta = float(match.group(1))
        except (TypeError, ValueError):
            delta = None
    else:
        for line in raw.splitlines():
            low = line.lower()
            if "favor" not in low:
                continue
            if not (line.lstrip().startswith(("<", "＜")) or "</" in low):
                continue
            found = _FAVOR_LINE_RE.search(line)
            if not found:
                continue
            try:
                delta = float(found.group(0))
            except ValueError:
                delta = None
            break
    return strip_favor_tags(raw), delta


POSITIVE_WORDS = (
    "谢谢", "感谢", "喜欢", "爱你", "可爱", "好棒", "厉害", "开心", "高兴", "抱抱", "贴贴",
    "辛苦", "晚安", "早安", "想你", "陪你", "嘿嘿", "哈哈", "太好", "不错", "优秀", "温柔",
)
NEGATIVE_WORDS = (
    "滚", "傻", "笨", "蠢", "恶心", "讨厌", "闭嘴", "烦死", "去死", "废物", "垃圾", "别说话",
    "难看", "无聊", "生气", "讨厌你", "不理你", "无语", "服了", "神经",
)


def _count_hits(text: str, words) -> int:
    return sum(1 for word in words if word in text)


def text_sentiment(text: str) -> float:
    """A small score in roughly [-3, 3]; positive means a pleasant message."""
    body = text or ""
    if not body:
        return 0.0
    score = 0.0
    score += min(3, _count_hits(body, POSITIVE_WORDS)) * 0.8
    score -= min(3, _count_hits(body, NEGATIVE_WORDS)) * 1.2
    if "！" in body or "!" in body:
        score *= 1.1
    if body.count("哈") >= 3:
        score += 0.6
    return max(-3.0, min(3.0, score))


class MoodService:
    def __init__(self, plugin):
        self.plugin = plugin
        self._cache: Optional[Dict[str, float]] = None

    def _base(self) -> float:
        return float(self.plugin.cfg.get("mood.base", 60) or 60)

    def _half_life(self) -> float:
        hours = float(self.plugin.cfg.get("mood.half_life_hours", 12) or 12)
        return max(0.5, hours) * 3600.0

    def get(self) -> float:
        if not self.plugin.cfg.get("mood.enabled", True):
            return self._base()
        raw = self.plugin.sqlite.get_kv("mood", None)
        if not isinstance(raw, dict):
            return self._base()
        try:
            value = float(raw.get("value", self._base()))
            ts = float(raw.get("ts", time.time()))
        except (TypeError, ValueError):
            return self._base()
        elapsed = max(0.0, time.time() - ts)
        base = self._base()
        decayed = base + (value - base) * math.pow(0.5, elapsed / self._half_life())
        return clamp(decayed, 0.0, 100.0)

    def _store(self, value: float) -> None:
        self.plugin.sqlite.set_kv("mood", {"value": round(clamp(value, 0.0, 100.0), 2), "ts": time.time()})

    def _store_group_base(self, value: float) -> None:
        self.plugin.sqlite.set_kv(
            "mood_group_base",
            {"value": round(clamp(value, 0.0, 100.0), 2), "ts": time.time()},
        )

    def _group_base(self) -> float:
        raw = self.plugin.sqlite.get_kv("mood_group_base", None)
        if not isinstance(raw, dict):
            return self.get()
        try:
            value = float(raw.get("value", self.get()))
            ts = float(raw.get("ts", time.time()))
        except (TypeError, ValueError):
            return self.get()
        base = self._base()
        elapsed = max(0.0, time.time() - ts)
        return clamp(base + (value - base) * math.pow(0.5, elapsed / self._half_life()), 0.0, 100.0)

    def set(self, value: float) -> float:
        self._store(float(value))
        self._store_group_base(self.get())
        return self.get()

    def add(self, delta: float) -> float:
        return self.set(self.get() + float(delta))

    def observe(self, text: str, weight: float = 1.0, cap: Optional[float] = None) -> float:
        if not self.plugin.cfg.get("mood.enabled", True):
            return self.get()
        delta = text_sentiment(text) * weight
        if abs(delta) < 0.05:
            # Gentle drift toward the baseline so the mood is never frozen.
            base = self._base()
            delta = (base - self.get()) * 0.01
        if cap is not None:
            limit = abs(float(cap))
            delta = max(-limit, min(limit, delta))
        return self.set(self.get() + delta)

    def observe_group(self, text: str, weight: float = 1.0) -> float:
        """Move mood only inside the group budget set by the owner/private baseline.

        Group members collectively may shift the mood at most ±mood.group_swing
        around the baseline established by owner/manual/private interactions.
        """
        if not self.plugin.cfg.get("mood.enabled", True):
            return self.get()
        anchor = self._group_base()
        delta = text_sentiment(text) * weight
        if abs(delta) < 0.05:
            delta = (anchor - self.get()) * 0.01
        swing = abs(float(self.plugin.cfg.get("mood.group_swing", 10) or 10))
        target = clamp(self.get() + delta, anchor - swing, anchor + swing)
        self._store(target)
        return self.get()

    def label(self) -> str:
        value = self.get()
        if value < 20:
            return "很低落"
        if value < 40:
            return "有点闷"
        if value < 60:
            return "平静"
        if value < 80:
            return "开心"
        return "超级开心"

    def chatty(self) -> float:
        """0.6..1.4 multiplier used by reply/proactive rolls."""
        if not self.plugin.cfg.get("mood.enabled", True):
            return 1.0
        return clamp(0.6 + self.get() / 100.0 * 0.8, 0.6, 1.4)

    def prompt_line(self) -> str:
        if not self.plugin.cfg.get("mood.enabled", True):
            return ""
        value = self.get()
        tone = {
            "很低落": "你现在情绪很低落，说话偏少、偏安静，不要强撑热情。",
            "有点闷": "你现在情绪有点闷，语气可以淡淡的，偶尔撒娇或叹气。",
            "平静": "你现在心情平静，正常聊天就好。",
            "开心": "你现在心情不错，语气轻快一点，可以主动分享一点小事。",
            "超级开心": "你现在心情非常好，说话活泼、容易笑，也更愿意接话。",
        }[self.label()]
        return f"【心情】当前心情值 {value:.0f}/100（{self.label()}）。{tone}"


class FavorService:
    def __init__(self, plugin):
        self.plugin = plugin

    def _canonical(self, qq: Any) -> str:
        """Map an email identity to its verified bound QQ; unbound emails never get favor."""
        text = str(qq or "").strip()
        if not text or "@" not in text:
            return text
        try:
            binding = self.plugin.sqlite.get_mail_binding(text)
        except Exception:  # noqa: BLE001
            binding = None
        if binding and binding.get("status") == "verified" and binding.get("qq"):
            return str(binding.get("qq"))
        return ""

    def _limits(self):
        low = float(self.plugin.cfg.get("favor.min", -100) or -100)
        high = float(self.plugin.cfg.get("favor.max", 100) or 100)
        if high <= low:
            high = low + 100
        return low, high

    def get(self, qq: Any) -> float:
        qq = self._canonical(qq)
        if not qq:
            return 0.0
        value = self.plugin.sqlite.get_favor(qq)
        if value is None:
            value = float(self.plugin.cfg.get("favor.base", 0) or 0)
        return value

    def touch(self, qq: Any) -> None:
        """Create a favor row only after a real bot interaction."""
        qq = self._canonical(qq)
        if not qq or not self.plugin.cfg.get("favor.enabled", True):
            return
        if self.plugin.sqlite.get_favor(qq) is None:
            self.plugin.sqlite.set_favor(qq, float(self.plugin.cfg.get("favor.base", 0) or 0))

    def trust_caps(self) -> Dict[str, float]:
        raw = self.plugin.cfg.get("favor.trust_caps", {}) or {}
        caps = {}
        for band in ("low", "medium", "high"):
            try:
                caps[band] = float(raw.get(band, 100))
            except (TypeError, ValueError, AttributeError):
                caps[band] = 100.0
        return caps

    def cap_for(self, qq: Any) -> float:
        """Upper favor bound for the speaker's current trust band."""
        qq = self._canonical(qq)
        low, high = self._limits()
        try:
            trust = getattr(self.plugin, "trust", None)
            # Prefer the last known band even after the 30s cache expires; a
            # stale low-trust band must not silently fall back to medium (70).
            row = dict(getattr(trust, "_cache", {}).get(str(qq)) or {}) if trust else {}
            if not row and trust:
                row = trust.cached(qq)
        except Exception:  # noqa: BLE001
            row = {}
        if isinstance(row, dict) and row.get("owner"):
            return high
        try:
            if self.plugin.trust is not None and self.plugin.trust.is_owner(qq):
                return high
        except Exception:  # noqa: BLE001
            pass
        band = str((row or {}).get("band") or "medium")
        cap = self.trust_caps().get(band, high)
        return clamp(cap, low, high)

    def set(self, qq: Any, value: float) -> float:
        qq = self._canonical(qq)
        if not qq:
            return 0.0
        low, high = self._limits()
        high = min(high, self.cap_for(qq))
        value = clamp(float(value), low, high)
        self.plugin.sqlite.set_favor(qq, value)
        return value

    def enforce_cap(self, qq: Any) -> float:
        """Clamp an existing favor value down to the current trust cap."""
        current = self.get(qq)
        cap = self.cap_for(qq)
        if current > cap:
            self.set(qq, cap)
            return cap
        return current

    def add(self, qq: Any, delta: float) -> float:
        return self.set(qq, self.get(qq) + float(delta))

    def locks(self) -> Dict[str, bool]:
        raw = self.plugin.sqlite.get_kv("favor_locks", {})
        return raw if isinstance(raw, dict) else {}

    def is_locked(self, qq: Any) -> bool:
        if not qq:
            return False
        return bool(self.locks().get(str(qq)))

    def set_locked(self, qq: Any, locked: bool) -> bool:
        if not qq:
            return False
        data = self.locks()
        data[str(qq)] = bool(locked)
        self.plugin.sqlite.set_kv("favor_locks", data)
        return bool(locked)

    # -- bot-driven changes ------------------------------------------------
    def _max_step(self) -> float:
        try:
            return max(0.0, float(self.plugin.cfg.get("favor.max_step", 5)))
        except (TypeError, ValueError):
            return 5.0

    def _daily_limit(self) -> float:
        try:
            return float(self.plugin.cfg.get("favor.daily_limit", 30))
        except (TypeError, ValueError):
            return 30.0

    @staticmethod
    def _today() -> str:
        return time.strftime("%Y-%m-%d")

    def daily_state(self, qq: Any) -> Dict[str, float]:
        return self.plugin.sqlite.get_favor_daily(qq, self._today())

    def growth_factor(self, qq: Any) -> float:
        """Higher favor grows slower; returns 0.05..1.0 (square-root curve)."""
        low, high = self._limits()
        span = high - low
        if span <= 0:
            return 1.0
        remaining = max(0.0, (high - self.get(qq)) / span)
        return max(0.05, min(1.0, math.sqrt(remaining)))

    def adjust(self, qq: Any, raw_delta: float) -> Dict[str, Any]:
        """Apply a bot-decided delta after difficulty and daily caps.

        ``favor.daily_limit``: >0 caps each direction per local day, 0 means
        unlimited, -1 freezes changes. Returns a small report for logs/UI.
        """
        result: Dict[str, Any] = {"applied": 0.0, "before": self.get(qq), "after": self.get(qq), "reason": ""}
        if not qq or not self.plugin.cfg.get("favor.enabled", True):
            result["reason"] = "disabled"
            return result
        if not self.plugin.cfg.get("favor.bot_decides", True):
            result["reason"] = "manual"
            return result
        if self.is_locked(qq):
            result["reason"] = "locked"
            return result
        try:
            step = float(raw_delta)
        except (TypeError, ValueError):
            result["reason"] = "invalid"
            return result
        max_step = self._max_step()
        if max_step <= 0:
            result["reason"] = "step-disabled"
            return result
        step = clamp(step, -max_step, max_step)
        if step > 0:
            step = round(step * self.growth_factor(qq), 2)
        if abs(step) < 0.01:
            result["reason"] = "no-change"
            return result

        limit = self._daily_limit()
        if limit < 0:
            result["reason"] = "daily-frozen"
            return result
        daily = self.daily_state(qq)
        if limit > 0:
            if step > 0:
                remaining = limit - float(daily.get("gain", 0.0))
                if remaining <= 0:
                    result["reason"] = "daily-gain-limit"
                    return result
                step = min(step, remaining)
            else:
                remaining = limit - float(daily.get("loss", 0.0))
                if remaining <= 0:
                    result["reason"] = "daily-loss-limit"
                    return result
                step = max(step, -remaining)

        low, high = self._limits()
        high = min(high, self.cap_for(qq))
        before = self.get(qq)
        after = clamp(before + step, low, high)
        applied = round(after - before, 2)
        if abs(applied) < 0.01:
            result["reason"] = "range-limit"
            return result
        self.set(qq, after)
        self.plugin.sqlite.bump_favor_daily(
            qq,
            self._today(),
            gain=applied if applied > 0 else 0.0,
            loss=-applied if applied < 0 else 0.0,
        )
        result.update({"applied": applied, "before": before, "after": after, "reason": "ok"})
        return result

    def budget_note(self, qq: Any) -> str:
        limit = self._daily_limit()
        if limit < 0:
            return "（今天不会再变化）"
        if limit == 0:
            return ""
        daily = self.daily_state(qq)
        gain_left = max(0.0, limit - float(daily.get("gain", 0.0)))
        loss_left = max(0.0, limit - float(daily.get("loss", 0.0)))
        return f"（今天最多还能 +{gain_left:.0f} / -{loss_left:.0f}）"

    def observe(self, qq: Any, text: str) -> float:
        """Legacy keyword heuristic; off by default now that the bot decides."""
        if not self.plugin.cfg.get("favor.enabled", True) or not self.plugin.cfg.get("favor.auto", False) or not qq:
            return self.get(qq)
        score = text_sentiment(text)
        if score == 0:
            delta = 0.02
        elif score > 0:
            delta = min(1.5, score * 0.5)
        else:
            delta = max(-2.0, score * 0.8)
        return self.add(qq, delta)

    def band(self, qq: Any) -> str:
        value = self.get(qq)
        if value <= -60:
            return "非常反感"
        if value <= -20:
            return "不太喜欢"
        if value < 20:
            return "普通"
        if value < 60:
            return "有好感"
        return "很喜欢"

    def composite_weights(self) -> tuple:
        raw_fw = self.plugin.cfg.get("favor.composite_favor_weight", 0.3)
        raw_tw = self.plugin.cfg.get("favor.composite_trust_weight", 0.7)
        fw = float(0.3 if raw_fw is None else raw_fw)
        tw = float(0.7 if raw_tw is None else raw_tw)
        total = fw + tw
        if total <= 0:
            return 0.3, 0.7
        return fw / total, tw / total

    def composite(self, qq: Any, trust: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Composite reply score: favor*0.3 + trust*100*0.7, clamped to 0..100."""
        favor_enabled = bool(self.plugin.cfg.get("favor.enabled", True))
        value = float(self.get(qq) or 0.0) if favor_enabled else 0.0
        trust_score = float((trust or {}).get("score", 0.5) or 0.0)
        trust_score = max(0.0, min(1.0, trust_score))
        fw, tw = self.composite_weights()
        raw = value * fw + trust_score * 100.0 * tw
        score = max(0.0, min(100.0, raw))
        return {
            "score": round(score, 1),
            "band": self.composite_band(score),
            "favor": round(value, 1),
            "trust": round(trust_score, 3),
            "favor_weight": fw,
            "trust_weight": tw,
            "favor_enabled": favor_enabled,
        }

    @staticmethod
    def composite_band(score: float) -> str:
        if score < 20:
            return "非常反感"
        if score < 35:
            return "不太喜欢"
        if score < 50:
            return "普通"
        if score < 60:
            return "略有好感"
        if score < 80:
            return "比较喜欢"
        if score < 100:
            return "特别喜欢"
        return "情动"

    @staticmethod
    def composite_guidance(band: str) -> str:
        return {
            "非常反感": "拒绝亲近，保持距离",
            "不太喜欢": "客气疏远，简短聊天",
            "普通": "日常聊天，极有限接触，不接亲密称呼",
            "略有好感": "朋友级别，有限接触，不接亲密称呼",
            "比较喜欢": "亲近朋友，有限拥抱贴贴，不主动越界",
            "特别喜欢": "明显亲近，可撒娇用昵称，保持分寸",
            "情动": "允许轻微擦边，严禁黄色玩笑",
        }.get(band, "")

    def tone(self, qq: Any, trust: Optional[Dict[str, Any]] = None) -> str:
        favor_enabled = bool(self.plugin.cfg.get("favor.enabled", True))
        value = self.get(qq) if favor_enabled else 0.0
        favor_band = self.band(qq) if favor_enabled else "已关闭"
        info = self.composite(qq, trust)
        score = info["score"]
        composite = info["band"]
        guidance = {
            "非常反感": "拒绝一切亲近：不接亲密称呼、不抱、不贴贴、不撒娇，只保持礼貌距离；对方越界时明确拒绝并可用 <favor> 扣分。",
            "不太喜欢": "客气但疏远：正常聊天即可，不接受抱抱、贴贴、亲密称呼，也不主动开玩笑。",
            "普通": "日常聊天：自然、礼貌；只接受极其有限的虚拟肢体接触（如轻拍、短暂握手），不允许任何亲密称呼，不撒娇、不暧昧。",
            "略有好感": "朋友级别：可以多聊两句，允许有限的虚拟肢体接触（如轻拍肩膀、短暂拥抱），但不接受亲密称呼，不主动暧昧。",
            "比较喜欢": "亲近朋友：语气柔和，愿意关心；允许有限的拥抱、贴贴等虚拟接触，亲密称呼需对方先使用或明确同意，不主动越界。",
            "特别喜欢": "明显亲近：可以主动关心、撒娇、用昵称；接受拥抱、贴贴等接触，但保持分寸，不涉及性暗示。",
            "情动": "情动：允许轻微擦边（暧昧语气、亲密接触描写），但严禁黄色玩笑、性行为描写和露骨内容；对方升级时温柔拉回。",
        }[composite]
        trust_score = info["trust"]
        trust_label = (trust or {}).get("band_label") or (trust or {}).get("band") or "默认"
        source = str((trust or {}).get("source") or "default")
        from_mainline = source.startswith("mainline")
        source_note = "" if from_mainline or source.startswith("owner") else "（本地兜底/默认信任）"
        trust_title = "主线信任度" if from_mainline else "信任度（本地兜底）"
        budget = self.budget_note(qq) if favor_enabled else ""
        return (
            f"【对当前说话人的好感度】{value:.0f}（{favor_band}）{'' if favor_enabled else '，好感度开关已关闭，不计入综合分'}。\n"
            f"【{trust_title}】{trust_score:.2f}/1.00（{trust_label}）{source_note}。\n"
            f"【综合得分】{score:.1f}/100（好感度×{info['favor_weight']:.1f} + 信任度×100×{info['trust_weight']:.1f}）。\n"
            f"【回复策略·综合分】{composite}。{guidance}\n"
            "【全阶段禁令】不接黄腔、不涉政；遇到这类话题礼貌拒绝并转移。"
            f"{budget}"
        )

    def stage_block(self, qq: Any, trust: Optional[Dict[str, Any]] = None) -> str:
        rules = str(self.plugin.cfg.get("favor.stage_rules", "") or "").strip()
        if not rules:
            return ""
        comp = self.composite(qq, trust)
        return (
            f"【当前综合分】{comp['score']:.0f}/100（{comp['band']}）\n"
            f"【综合分各档相处规则】\n{rules}\n"
            "【说明】综合分档位是回复策略的第一优先级；好感阶段只记录长期关系，不单独决定亲密程度。\n"
        )

    def list(self, limit: int = 100) -> List[Dict[str, Any]]:
        rows = self.plugin.sqlite.list_favors(limit)
        rows = [row for row in rows if "@" not in str(row.get("qq") or "")]
        for row in rows:
            try:
                row["band"] = self.band(row.get("qq"))
                row["name"] = self.plugin.sqlite.latest_name(row.get("qq"))
                row["locked"] = self.is_locked(row.get("qq"))
                daily = self.daily_state(row.get("qq"))
                row["daily_gain"] = round(float(daily.get("gain", 0.0)), 2)
                row["daily_loss"] = round(float(daily.get("loss", 0.0)), 2)
            except Exception:  # noqa: BLE001
                row["band"] = ""
        return rows
