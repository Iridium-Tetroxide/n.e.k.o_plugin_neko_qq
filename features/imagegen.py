"""Image generation for the /生图 command.

Uses an OpenAI-compatible ``/v1/images/generations`` endpoint (the old DSH
bot used toolcode's ``gpt-image-2.6-sunburst``).  Quotas follow the four
windows of the old plugin: ten minutes, five hours, 24 hours and one week.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

WINDOWS: Tuple[Tuple[str, int, str], ...] = (
    ("ten_minutes", 600, "10 分钟"),
    ("five_hours", 18000, "5 小时"),
    ("day", 86400, "24 小时"),
    ("week", 604800, "7 天"),
)

# Used to drop preset clauses the user has already specified themselves.
_CLOTHING_WORDS = (
    "dress", "gown", "skirt", "overskirt", "underskirt", "blouse", "shirt", "uniform",
    "outfit", "clothes", "clothing", "costume", "jacket", "coat", "robe", "suit",
    "corset", "sash", "stockings", "tights", "shoes", "heels", "boots", "trousers",
    "pants", "collar", "sleeve", "sleeves", "cuff", "cuffs", "neckline", "hem",
    "embroidery", "embroidered", "lace", "lacy", "ruffle", "ruffles", "ruffled",
    "pleat", "pleats", "pleated", "button", "buttons", "belt", "glove", "gloves",
    "scarf", "apron", "vest", "cardigan", "sweater", "hoodie", "kimono", "qipao",
    "hanfu", "pattern", "print", "tassel", "tassels",
    "服装", "衣服", "裙子", "长裙", "短裙", "连衣裙", "校服", "学院风", "制服",
    "外套", "衬衫", "西装", "长袍", "礼服", "裤", "丝袜", "鞋", "靴", "穿搭",
    "领口", "衣领", "袖子", "袖口", "裙摆", "下摆", "刺绣", "蕾丝", "褶皱",
    "荷叶边", "纽扣", "扣子", "腰带", "手套", "围巾", "披肩", "背心", "毛衣",
    "卫衣", "和服", "旗袍", "汉服", "花纹", "图案", "流苏",
    "校园风", "校园", "水手服", "jk", "lolita", "洛丽塔", "女仆装", "泳装", "睡衣", "运动服", "哥特", "朋克",
)
# Head-mounted items stay even when a clothing instruction collides.
_HEAD_WORDS = (
    "hair", "head", "ornament", "ornaments", "clip", "clips", "crown", "tiara",
    "headband", "发饰", "头饰", "发夹", "发簪", "发带", "发冠",
)
# Hair/head/body accessories are NOT clothing: even when a clothing instruction
# collides with the preset, these details must stay.
_ACCESSORY_WORDS = (
    "hair", "head", "ornament", "ornaments", "clip", "clips", "bow", "bows",
    "ribbon", "ribbons", "pendant", "pendants", "earring", "earrings",
    "necklace", "necklaces", "bracelet", "bracelets", "ring", "rings",
    "crown", "tiara", "hat", "headband",
    "头饰", "发饰", "发夹", "蝴蝶结", "发带", "耳环", "项链", "手链", "戒指",
    "王冠", "帽子", "发箍",
)
_ACTION_WORDS = (
    "sitting", "standing", "lying", "walking", "running", "jumping", "reading",
    "holding", "waving", "leaning", "looking", "pose", "action", "hands",
    "坐", "站", "躺", "趴", "蹲", "跑", "跳", "走", "看书", "阅读", "拿着",
    "抱", "挥", "靠", "倚", "看向", "回头", "伸手", "姿势", "动作", "打伞",
    "喝", "吃", "抱膝", "托腮",
)


class ImageError(RuntimeError):
    pass


class ImageService:
    def __init__(self, plugin) -> None:
        self.plugin = plugin
        self._session: Optional[aiohttp.ClientSession] = None
        self._presets_cache: Optional[Tuple[float, List[Dict[str, Any]]]] = None
        self._proxy_dead_until = 0.0

    # -- helpers -----------------------------------------------------------
    def _cfg(self, path: str, default=None):
        return self.plugin.cfg.get(f"image.{path}", default)

    def presets(self) -> List[Dict[str, Any]]:
        cached = self._presets_cache
        if cached and time.time() - cached[0] < 60:
            return cached[1]
        paths = [
            Path(self.plugin.plugin_dir) / "assets" / "image-presets.json",
            self.plugin.data_dir / "presets" / "image-presets.json",
        ]
        data: List[Dict[str, Any]] = []
        for path in paths:
            try:
                if not path.exists():
                    continue
                raw = json.loads(path.read_text(encoding="utf-8"))
                data = [p for p in (raw.get("presets") or []) if isinstance(p, dict)]
                if data:
                    break
            except Exception:  # noqa: BLE001
                continue
        self._presets_cache = (time.time(), data)
        return data

    def catalog_hint(self, max_presets: int = 9, desc_chars: int = 90) -> str:
        """A short character catalogue used when the model looks at a picture.

        It is only a reference: the reply prompt tells the model to name a
        character solely when the visual traits clearly match, otherwise to
        describe the picture without forcing a preset.
        """
        lines: List[str] = []
        for preset in self.presets()[:max_presets]:
            name = str(preset.get("name") or "").strip()
            if not name:
                continue
            aliases = [str(a).strip() for a in (preset.get("aliases") or []) if str(a).strip()]
            desc = re.sub(r"\s+", " ", str(preset.get("appearance") or "")).strip()
            if len(desc) > desc_chars:
                desc = desc[:desc_chars].rstrip("，,。 ") + "…"
            label = f"{name}（{' / '.join(aliases[:3])}）" if aliases else name
            lines.append(f"- {label}：{desc}" if desc else f"- {label}")
        if not lines:
            return ""
        return (
            "【参考角色库】判断图中人物时使用这些设定。规则：\n"
            "1. 用户没有问具体角色时：只有发色、发型、服装、配饰等特征明显吻合才点名"
            "（例如「这是 Claude（橙发文学大小姐）」）；对不上就只描述画面，"
            "不要主动说「不像 / 不是某某」，也不要硬套或猜。\n"
            "2. 用户明确问「这是谁 / 像不像 X / 是不是 X」时：可以按特征回答；"
            "若不像，再说明差异，且只对比用户问到的角色。\n"
            "3. 不要因为场景、文字或画风相似就认定角色。\n"
            + "\n".join(lines)
        )

    @staticmethod
    def _alias_candidates(preset: Dict[str, Any]) -> List[str]:
        names = [str(a).strip() for a in (preset.get("aliases") or []) if str(a).strip()]
        name = str(preset.get("name") or "")
        head = name.split("（")[0].strip()
        if head:
            names.append(head)
        return names

    @staticmethod
    def _match_words(haystack: str, words: Tuple[str, ...]) -> bool:
        for word in words:
            if word.isascii():
                if re.search(r"(?<![a-z])" + re.escape(word) + r"(?![a-z])", haystack):
                    return True
            elif word in haystack:
                return True
        return False

    @staticmethod
    def _clause_kind(clause: str) -> str:
        low = clause.lower()
        if ImageService._match_words(low, _HEAD_WORDS):
            return "other"
        if ImageService._match_words(low, _ACTION_WORDS):
            return "action"
        if ImageService._match_words(low, _CLOTHING_WORDS):
            return "clothing"
        if ImageService._match_words(low, _ACCESSORY_WORDS):
            return "other"
        return "other"

    def resolve_prompt_detailed(self, text: str) -> Dict[str, Any]:
        body = str(text or "").strip()
        if body[:7].lower() == "prompt:":
            body = body[7:].strip()
        elif body[:6].lower() == "prompt":
            body = body[6:].lstrip(" :：")
        lowered = body.lower()
        best: Optional[Dict[str, Any]] = None
        best_len = 0
        best_at = len(body) + 1
        for preset in self.presets():
            for alias in self._alias_candidates(preset):
                low = alias.lower().strip()
                if not low:
                    continue
                idx = lowered.find(low)
                if idx < 0:
                    continue
                # Prefer the longest alias; for ties prefer the earliest mention.
                if len(low) > best_len or (len(low) == best_len and idx < best_at):
                    best, best_len, best_at = preset, len(low), idx
        if not best:
            return {"prompt": body, "preset": "", "omitted": [], "kept": []}

        appearance = str(best.get("appearance") or "").strip()
        wants_clothing = self._match_words(lowered, _CLOTHING_WORDS)
        wants_action = self._match_words(lowered, _ACTION_WORDS)
        kept: List[str] = []
        omitted: List[str] = []
        for clause in re.split(r"[,，;；]\s*", appearance):
            part = clause.strip()
            if not part:
                continue
            kind = self._clause_kind(part)
            if (kind == "clothing" and wants_clothing) or (kind == "action" and wants_action):
                omitted.append(part)
            else:
                kept.append(part)
        supplement = ", ".join(kept)
        rest = (body[:best_at] + body[best_at + best_len:]).strip()
        rest = re.sub(r"^[\s,，。;；:：、\-—~]+", "", rest)
        rest = re.sub(r"[\s,，;；:：、\-—~]+$", "", rest)
        rest = re.sub(r"\s{2,}", " ", rest)
        prompt = ", ".join(part for part in (supplement, rest) if part)
        return {
            "prompt": prompt,
            "preset": str(best.get("name") or ""),
            "omitted": omitted,
            "kept": kept,
        }

    def resolve_prompt(self, text: str) -> Tuple[str, str]:
        """Return (prompt, preset_name).  Preset clauses the user already specified are dropped."""
        detail = self.resolve_prompt_detailed(text)
        return str(detail.get("prompt") or ""), str(detail.get("preset") or "")

    def _provider(self) -> Dict[str, Any]:
        providers = self.plugin.llm.providers()
        wanted = str(self._cfg("provider_id", "") or "").strip()
        provider = None
        if wanted:
            provider = next((p for p in providers if p.get("id") == wanted), None)
            if not provider:
                raise ImageError(f"找不到提供方 {wanted}")
        if not provider:
            provider = self.plugin.llm.global_provider()
        if not provider:
            raise ImageError("还没有配置模型提供方")
        if provider.get("type") == "host":
            raise ImageError("host 提供方不支持生图，请在生图页填写接口地址和 API Key")
        if not provider.get("api_key"):
            raise ImageError("这个提供方没有 API Key")
        return provider

    def allowed(self, chat_type: str, chat_id: Any, qq: str = "") -> bool:
        """Independent access list for /生图; the owner is always allowed."""
        cfg = self.plugin.cfg
        owner = str(cfg.get("access.owner_qq", "") or "")
        if owner and str(qq) == owner:
            return True
        if str(chat_type) == "group":
            if bool(self._cfg("allow_all_groups", True)):
                return True
            return str(chat_id) in {str(x) for x in cfg.string_list("image.allow_groups")}
        if bool(self._cfg("allow_all_private", True)):
            return True
        return str(chat_id) in {str(x) for x in cfg.string_list("image.allow_private")}

    def _target(self) -> Dict[str, Any]:
        """Resolve the image endpoint: custom base_url/key first, provider otherwise."""
        base_url = str(self._cfg("base_url", "") or "").strip()
        api_key = str(self._cfg("api_key", "") or "").strip()
        model = str(self._cfg("model", "gpt-image-2.6-sunburst") or "gpt-image-2.6-sunburst").strip()
        proxy = str(
            self._cfg("proxy", "")
            or os.environ.get("HTTPS_PROXY")
            or os.environ.get("https_proxy")
            or ""
        ).strip()
        if base_url:
            if not api_key:
                provider = self._provider()
                api_key = str(provider.get("api_key") or "")
            if not api_key:
                raise ImageError("生图接口填了地址，但还没有 API Key")
            return {"base_url": base_url, "api_key": api_key, "model": model, "custom": True, "proxy": proxy}
        provider = self._provider()
        return {
            "base_url": str(provider.get("base_url") or ""),
            "api_key": str(provider.get("api_key") or ""),
            "model": model,
            "custom": False,
            "proxy": proxy,
        }

    @staticmethod
    def _endpoint(base_url: str) -> str:
        base = str(base_url or "").strip().rstrip("/")
        if base.endswith("/images/generations"):
            return base
        if base.endswith("/v1"):
            return base + "/images/generations"
        return base + "/v1/images/generations"

    def _limit(self, key: str) -> int:
        return int(self._cfg(f"quota_{key}", 0) or 0)

    def _resets(self) -> Dict[str, float]:
        try:
            raw = self.plugin.sqlite.get_kv("quota_resets:image", {}) or {}
        except Exception:  # noqa: BLE001
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        out: Dict[str, float] = {}
        for key, value in raw.items():
            try:
                out[str(key)] = float(value)
            except Exception:  # noqa: BLE001
                continue
        return out

    def _reset_ts(self, window: str = "") -> float:
        resets = self._resets()
        if window:
            return float(resets.get(window, 0) or 0)
        return max([0.0] + list(resets.values()))

    def quota(self) -> List[Dict[str, Any]]:
        now = time.time()
        resets = self._resets()
        try:
            legacy = float(self.plugin.sqlite.get_kv("quota_reset:image", 0) or 0)
        except Exception:  # noqa: BLE001
            legacy = 0.0
        out: List[Dict[str, Any]] = []
        for key, seconds, label in WINDOWS:
            limit = self._limit(key)
            reset_at = max(legacy, float(resets.get(key, 0) or 0))
            since = max(now - seconds, reset_at)
            used = self.plugin.sqlite.count_image_usage(since)
            out.append(
                {
                    "key": key,
                    "label": label,
                    "limit": limit,
                    "used": used,
                    "left": max(0, limit - used) if limit > 0 else -1,
                    "reset_at": reset_at,
                }
            )
        return out

    def reset_quota(self, window: str = "") -> Dict[str, Any]:
        now = time.time()
        resets = self._resets()
        key = str(window or "").strip()
        if key in {w[0] for w in WINDOWS}:
            resets[key] = now
        else:
            resets = {w[0]: now for w in WINDOWS}
            self.plugin.sqlite.set_kv("quota_reset:image", now)
        self.plugin.sqlite.set_kv("quota_resets:image", resets)
        return {"ok": True, "window": key or "all", "quota": self.quota()}

    def _blocked(self) -> Optional[str]:
        for item in self.quota():
            limit = int(item["limit"])
            if limit < 0:
                return "生图已暂停（额度设为 -1）"
            if limit > 0 and int(item["used"]) >= limit:
                return f"{item['label']}的生图额度用完了（{item['used']}/{limit}）"
        return None

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # -- generation --------------------------------------------------------
    async def generate(self, text: str, qq: str = "") -> Dict[str, Any]:
        if not self._cfg("enabled", True):
            raise ImageError("生图功能没开")
        blocked = self._blocked()
        if blocked:
            raise ImageError(blocked)
        detail = self.resolve_prompt_detailed(text)
        prompt = str(detail.get("prompt") or "")
        preset = str(detail.get("preset") or "")
        if not prompt:
            raise ImageError("要画什么呢？用 /生图 后面跟描述")
        target = self._target()
        model = target["model"]
        size = str(self._cfg("size", "1024x1024"))
        timeout = float(self._cfg("timeout", 180) or 180)
        body = {"model": model, "prompt": prompt, "n": 1, "size": size}
        url = self._endpoint(target["base_url"])
        session = await self._http()
        proxy = target.get("proxy") or None
        candidates = []
        if proxy and time.time() >= self._proxy_dead_until:
            candidates.append(proxy)
        candidates.append(None)
        payload = None
        last_error = None
        for candidate in candidates:
            try:
                async with session.post(
                    url,
                    json=body,
                    headers={"Authorization": f"Bearer {target['api_key']}", "Content-Type": "application/json"},
                    timeout=aiohttp.ClientTimeout(total=timeout),
                    proxy=candidate,
                ) as resp:
                    raw = await resp.read()
                    if resp.status != 200:
                        detail = raw.decode("utf-8", "replace")[:300]
                        raise ImageError(f"图像接口 HTTP {resp.status}: {detail}")
                    payload = json.loads(raw.decode("utf-8", "replace"))
                break
            except ImageError:
                raise
            except asyncio.TimeoutError as exc:
                raise ImageError("图像接口超时了，稍后再试") from exc
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if candidate:
                    # A configured proxy that refuses connections must not take
                    # the whole image command down; retry directly and skip it
                    # for a few minutes.
                    self._proxy_dead_until = time.time() + 300
                    continue
                raise ImageError(f"图像接口出错: {exc}") from exc
        if payload is None:
            raise ImageError(f"图像接口出错: {last_error}")

        items = payload.get("data") or []
        if not items:
            raise ImageError(f"图像接口没有返回图片: {str(payload)[:200]}")
        item = items[0]
        data: Optional[bytes] = None
        if item.get("b64_json"):
            data = base64.b64decode(item["b64_json"])
        elif item.get("url"):
            try:
                async with session.get(item["url"], timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                    if resp.status != 200:
                        raise ImageError(f"下载图片失败 HTTP {resp.status}")
                    data = await resp.read()
            except ImageError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ImageError(f"下载图片失败: {exc}") from exc
        if not data:
            raise ImageError("图像接口返回里没有图片数据")

        folder = Path(self.plugin.data_dir) / "images"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"img_{int(time.time() * 1000)}.png"
        path.write_bytes(data)
        self.plugin.sqlite.log_image_usage(qq, prompt)
        return {
            "ok": True,
            "prompt": prompt,
            "preset": preset,
            "omitted": detail.get("omitted") or [],
            "model": model,
            "path": str(path),
            "bytes": data,
            "quota": self.quota(),
        }

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": bool(self._cfg("enabled", True)),
            "model": self._cfg("model", ""),
            "base_url": self._cfg("base_url", ""),
            "api_key_set": bool(str(self._cfg("api_key", "") or "").strip()),
            "custom_endpoint": bool(str(self._cfg("base_url", "") or "").strip()),
            "quota": self.quota(),
            "presets": len(self.presets()),
            "recent": self.plugin.sqlite.recent_image_usage(10),
            "reset_at": self._reset_ts(),
            "resets": self._resets(),
        }
