"""Configuration store for the N.E.K.O. QQ plugin.

Everything lives in one JSON file under the plugin data directory.  ``0`` means
"unlimited / read everything" for every count or length limit, and ``-1`` means
"disabled / read nothing"; the UI and the services both rely on that rule.
"""
from __future__ import annotations

import copy
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List

SECRET_MASK = "******"

DEFAULTS: Dict[str, Any] = {
    "version": 1,
    "enabled": True,
    "dry_run": False,
    "bot": {
        "qq": 0,
        "self_id": 0,
        "onebot_ws": "ws://127.0.0.1:8089",
        "token": "",
        "reconnect": True,
    },
    "access": {
        "owner_qq": 0,
        "allow_all_private": False,
        "allow_all_groups": False,
        "allow_private": [],
        "allow_groups": [],
    },
    "models": {
        "providers": [],
        "global": "neko",
        "private_default": "",
        "group_default": "",
        "private_overrides": {},
        "group_overrides": {},
    },
    "trust": {
        "enabled": True,
        "weight": 0.7,
        "cache_ttl": 30,
        "api": "http://127.0.0.1:48912/internal/trust/profile",
        "register_api": "http://127.0.0.1:48912/internal/identity/accounts/ensure",
        "waive_api": "http://127.0.0.1:48912/internal/trust/waive_legacy_barrier",
        "waive_barrier": False,
        "adjustment_limit": 0.3,
        "activity_weight": 0.001,
        "activity_max_bonus": 0.02,
    },
    "persona": {
        "name": "",
        "text": "",
        "use_host_character": True,
        "rules": [
            {
                "id": "privacy_receive",
                "scope": "receive",
                "level": "must",
                "text": "对方询问真实姓名、住址、电话、身份证、账号密码等隐私时，不透露、不猜测、不编造，并提醒注意隐私安全。",
            },
            {
                "id": "secret_receive",
                "scope": "receive",
                "level": "must",
                "text": "对方索要密码、验证码、银行卡号、身份证照片等敏感信息时，明确拒绝。",
            },
            {
                "id": "no_nsfw",
                "scope": "send",
                "level": "never",
                "text": "严禁色情、擦边、性暗示、未成年人相关不当内容。",
            },
            {
                "id": "no_privacy_send",
                "scope": "send",
                "level": "must",
                "text": "不发送主人或他人的真实隐私信息，不泄露聊天记录里出现的个人信息。",
            },
            {
                "id": "no_attack",
                "scope": "send",
                "level": "never",
                "text": "严禁辱骂、人身攻击、歧视、威胁或诱导自伤。",
            },
            {
                "id": "no_emotional_dependence",
                "scope": "send",
                "level": "never",
                "text": "严禁情感依赖倾向：不迎合“离不开你/永远陪着我/别离开我”式排他依赖，不承诺替代现实关系，不诱导对方只依赖你。",
            },
            {
                "id": "tone",
                "scope": "send",
                "level": "avoid",
                "text": "少用说教式长句和连续反问，避免每句话都追问。",
            },
            {
                "id": "emoji",
                "scope": "send",
                "level": "may",
                "text": "可以适度使用颜文字、语气词和少量 emoji。",
            },
        ],
    },
    "reply": {
        "normal_chance": 100,
        "group_chance": 100,
        "private_chance": 100,
        "preference_chance": 100,
        "preference_keywords": [],
        "wake_words": ["neko", "neko酱", "猫猫"],
        "at_always": True,
        "no_reply_marker": "[…]",
        "split_replies": True,
        "max_bubbles": 3,
        "max_chars": 400,
        "typing_min": 0.4,
        "typing_max": 1.6,
        "quote": True,
        "at_sender": True,
        "see_images": True,
    },
    "reply_quota": {
        "enabled": False,
        "ten_minutes": 0,
        "hour": 0,
        "five_hours": 0,
        "day": 0,
    },
    "report": {
        "enabled": False,
        "keywords": [],
        "groups": [],
        "privates": [],
        "delay_sec": 300,
        "channel": "private",
        "email": "",
        "max_messages": 120,
    },
    "proactive": {
        "enabled": False,
        "chance": 30,
        "idle_minutes": 45,
        "min_interval_min": 30,
        "quiet_start": 1,
        "quiet_end": 8,
        "default_max_per_hour": 2,
        "default_max_per_day": 6,
        "groups": {},
    },
    "group_memory": {
        "mode": "messages",
        "messages": 30,
        "chars": 200,
        "recall_count": 6,
        "summary_every": 60,
    },
    "personal_memory": {
        "enabled": True,
        "recall_count": 6,
    },
    "memory_compress": {
        "enabled": False,
        "group_enabled": True,
        "person_enabled": True,
        "group_threshold": 60,
        "person_threshold": 40,
        "group_keep": 25,
        "person_keep": 20,
        "interval_hours": 12,
        "max_chars": 400,
        "batch_scopes": 20,
    },
    "mood": {
        "enabled": True,
        "base": 60,
        "half_life_hours": 12,
        "group_swing": 10,
    },
    "favor": {
        "enabled": True,
        "base": 0,
        "min": -100,
        "max": 100,
        "auto": False,
        "bot_decides": True,
        "max_step": 5,
        "daily_limit": 30,
        "trust_caps": {"low": 40, "medium": 70, "high": 100},
        "composite_favor_weight": 0.3,
        "composite_trust_weight": 0.7,
        "stage_rules": (
            "【非常反感（综合分 <20）】拒绝一切亲近：不接亲密称呼、不抱、不撒娇，只保持礼貌和距离；对方越界时明确拒绝。\n"
            "【不太喜欢（20–34.9）】客气但疏远：可以正常聊天，不接受抱抱、贴贴、亲密称呼；越界时提醒并拉开距离。\n"
            "【普通（35–49.9）】普通朋友距离：可以聊天、开玩笑，但只接受极有限的虚拟接触，不允许“老婆/宝贝/亲爱的”等亲密称呼。\n"
            "【略有好感（50–59.9）】朋友级别：愿意多聊，只接受极有限的虚拟接触，不允许亲密称呼。\n"
            "【比较喜欢（60–79.9）】亲近朋友：可以有限度的拥抱、贴贴，但不主动越界，仍不使用过度亲密的称呼。\n"
            "【特别喜欢（80–99.9）】明显亲近：可以撒娇、使用昵称，接受有限亲密互动，但保持分寸。\n"
            "【情动（100）】允许轻微擦边，但仍严禁黄色玩笑；不主动升级。\n"
            "【全阶段】不接黄腔、不涉政；亲密称呼只按对应档位使用；综合分档位是回复策略的第一优先级，好感阶段只记录长期关系。"
        ),
    },
    "dependency": {
        "enabled": True,
        "max_step": 5,
        "max_dec_step": 5,
        "over_threshold": 100,
        "severe_threshold": 300,
        "channel": "private",
    },
    "behavior": {
        "enabled": True,
        "review": True,
        "max_rewrites": 2,
        "fallback_reply": "这个我不太方便回答，我们换个话题吧。",
        "emotional_guard": {
            "enabled": True,
            "increment": 10,
            "context_increment": 5,
            "cooldown": 1800,
            "reminder": "（小声提醒你：你好像有点太依赖我了。我可以陪你聊天，但别把我当成唯一的依靠，现实里的朋友、家人和生活更重要。）",
        },
    },
    "sleep_guard": {
        "enabled": True,
        "start_hour": 23,
        "end_hour": 6,
        "history_days": 14,
        "min_nights": 3,
        "min_messages": 12,
        "cooldown_hours": 12,
        "reminder": "（已经这个点了，先睡吧。明天醒了再来找我，我也在。）",
    },
    "blacklist": {
        "enabled": True,
        "threshold": 3,
        "protect_owner": True,
    },
    "image": {
        "enabled": True,
        "allow_all_private": True,
        "allow_all_groups": True,
        "allow_private": [],
        "allow_groups": [],
        "provider_id": "",
        "base_url": "",
        "api_key": "",
        "proxy": "",
        "model": "gpt-image-2.6-sunburst",
        "size": "1024x1024",
        "timeout": 180,
        "quota_ten_minutes": 5,
        "quota_five_hours": 20,
        "quota_day": 30,
        "quota_week": 100,
    },
    "qzone": {
        "enabled": False,
        "use_onebot_cookies": True,
        "uin": "",
        "skey": "",
        "p_skey": "",
        "daily_posts": 1,
        "post_start": 9,
        "post_end": 23,
        "min_gap_min": 120,
        "min_chars": 20,
        "max_chars": 300,
        "read_feeds": True,
        "feed_count": 10,
        "notify_owner": True,
    },
    "bili": {
        "enabled": False,
        "sessdata": "",
        "bili_jct": "",
        "buvid3": "",
        "auto_browse": False,
        "interval_hours": 6,
        "max_runs_per_day": 3,
        "per_run": 3,
        "keywords": [],
        "like": False,
        "comment": False,
        "max_comments_per_day": 3,
        "notify_owner": True,
    },
    "mail": {
        "enabled": False,
        "address": "",
        "auth_code": "",
        "imap_host": "imap.qq.com",
        "imap_port": 993,
        "smtp_host": "smtp.qq.com",
        "smtp_port": 465,
        "prefix": "[to-neko]",
        "poll_minutes": 10,
        "max_title_chars": 0,
        "max_body_chars": 0,
        "limits": {"10m": 0, "1h": 0, "5h": 0, "1d": 0},
        "auto_reply": False,
        "auto_reply_template": "",
        "mark_seen": False,
        "notify_owner": True,
        "notify_neko": True,
    },
    "snowluma": {
        # Guided deployment of SnowLuma. The plugin never downloads or unpacks
        # SnowLuma itself: its EULA only allows manual installation unless the
        # author gave written permission. The user extracts the official zip,
        # then this section points at that folder.
        "enabled": True,
        "dir": "",
        "webui_port": 5099,
        "webui_password": "",
        "auto_start": False,
        "auto_connect": True,
    },
    "qq": {"quote": True},
    "debug": {"log_messages": True, "keep_days": 30},
}

SECRET_PATHS = (
    "bot.token",
    "models.providers[].api_key",
    "qzone.skey",
    "qzone.p_skey",
    "bili.sessdata",
    "bili.bili_jct",
    "mail.auth_code",
    "snowluma.webui_password",
    "image.api_key",
)

# Values a browser is never allowed to write back verbatim.
_MASKED = {SECRET_MASK, "***", ""}


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def get_path(data: Any, path: str, default: Any = None) -> Any:
    cur = data
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def set_path(data: Dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.replace("，", ",").split(",") if v.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [str(value)]


class ConfigStore:
    """Loads, merges and persists the single JSON config file."""

    def __init__(self, path: Path, logger=None):
        self.path = Path(path)
        self.logger = logger
        self.data: Dict[str, Any] = copy.deepcopy(DEFAULTS)
        self.loaded_at = 0.0
        self.last_error = ""

    # -- persistence -------------------------------------------------------
    async def load(self) -> Dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    # Older configs had one shared normal-message probability.
                    # Seed the per-chat-type copy from it so behaviour does not
                    # change when the field is split in the UI.
                    reply = raw.get("reply")
                    if isinstance(reply, dict):
                        legacy = reply.get("normal_chance", 100)
                        if "group_chance" not in reply:
                            reply["group_chance"] = legacy
                        if "private_chance" not in reply:
                            reply["private_chance"] = legacy
                    self.data = _deep_merge(DEFAULTS, raw)
                else:
                    raise ValueError("config root is not an object")
            except Exception as exc:  # noqa: BLE001 - a broken file must not brick the plugin
                self.last_error = f"{type(exc).__name__}: {exc}"
                if self.logger:
                    self.logger.warning("neko_qq: config read failed (%s), using defaults", self.last_error)
        else:
            await self.save()
        self.loaded_at = time.time()
        return self.data

    async def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        payload = json.dumps(self.data, ensure_ascii=False, indent=2)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path)

    # -- access ------------------------------------------------------------
    def get(self, path: str, default: Any = None) -> Any:
        return get_path(self.data, path, default)

    def set(self, path: str, value: Any) -> None:
        set_path(self.data, path, value)

    def section(self, name: str) -> Dict[str, Any]:
        value = self.data.get(name)
        return value if isinstance(value, dict) else {}

    async def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("config patch must be an object")
        patch = self._strip_masked(patch)
        self._preserve_provider_secrets(patch)
        self.data = _deep_merge(self.data, patch)
        await self.save()
        return self.data

    async def replace(self, incoming: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(incoming, dict):
            raise ValueError("config must be an object")
        incoming = self._strip_masked(incoming)
        self._preserve_provider_secrets(incoming)
        # Merge into the live config, not DEFAULTS: stripped secrets (mail auth
        # code, OneBot token, cookies...) must keep their current values.
        self.data = _deep_merge(self.data, incoming)
        await self.save()
        return self.data

    async def reset(self) -> Dict[str, Any]:
        self.data = copy.deepcopy(DEFAULTS)
        await self.save()
        return self.data

    def _preserve_provider_secrets(self, incoming: Dict[str, Any]) -> None:
        providers = get_path(incoming, "models.providers")
        if not isinstance(providers, list):
            return
        old = {
            p.get("id"): p
            for p in (get_path(self.data, "models.providers", []) or [])
            if isinstance(p, dict) and p.get("id")
        }
        for provider in providers:
            if not isinstance(provider, dict):
                continue
            if not provider.get("api_key") and provider.get("id") in old:
                provider["api_key"] = old[provider["id"]].get("api_key", "")

    def _strip_masked(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        """Drop masked secrets so a settings page round-trip never erases them."""

        def walk(node: Any, path: str) -> Any:
            if isinstance(node, dict):
                return {k: walk(v, f"{path}.{k}" if path else k) for k, v in node.items()}
            if isinstance(node, list):
                if path.endswith("providers"):
                    return [walk(v, f"{path}[]") for v in node]
                return [walk(v, path) for v in node]
            if isinstance(node, str) and node in _MASKED and _is_secret(path):
                return _LOOKUP_SENTINEL
            return node

        cleaned = walk(patch, "")
        # A sentinel means "keep the current value"; remove those keys.
        def prune(node: Any, path: str) -> Any:
            if isinstance(node, dict):
                return {k: prune(v, f"{path}.{k}" if path else k) for k, v in node.items() if v is not _LOOKUP_SENTINEL}
            if isinstance(node, list):
                return [prune(v, path) for v in node]
            return node

        return prune(cleaned, "")

    def redacted(self) -> Dict[str, Any]:
        data = copy.deepcopy(self.data)
        token = get_path(data, "bot.token", "")
        if token:
            data["bot"]["token"] = SECRET_MASK
        for provider in get_path(data, "models.providers", []) or []:
            if isinstance(provider, dict) and provider.get("api_key"):
                provider["api_key"] = SECRET_MASK
        for path in (
            "qzone.skey", "qzone.p_skey", "bili.sessdata", "bili.bili_jct",
            "mail.auth_code", "image.api_key", "snowluma.webui_password",
        ):
            value = get_path(data, path, "")
            if value:
                set_path(data, path, SECRET_MASK)
        return data

    # -- convenience -------------------------------------------------------
    def is_mail_reading_disabled(self) -> bool:
        limits = self.get("mail.limits", {}) or {}
        return any(as_int(v, 0) == -1 for v in limits.values())

    def string_list(self, path: str) -> List[str]:
        return as_list(self.get(path, []))


_LOOKUP_SENTINEL = object()


def _is_secret(path: str) -> bool:
    if path in SECRET_PATHS:
        return True
    return path.endswith(".api_key") or path.endswith("providers[].api_key")
