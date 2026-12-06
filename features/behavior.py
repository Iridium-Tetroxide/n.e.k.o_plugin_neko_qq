"""Behavior rules (行为准则) and the blacklist (小黑屋) for the QQ plugin.

Rules are split by *when* they apply:

* ``receive`` – the model must respect them when reading an incoming message.
* ``send``    – every outgoing draft is reviewed against them before sending.

The four levels are ``must`` / ``may`` / ``avoid`` / ``never``.  Only ``must``
and ``never`` are hard gates; ``avoid`` is reported as a warning and ``may`` is
just a suggestion.  When a draft fails, the bot asks the model to rewrite it and
reviews again, up to a small number of attempts.

The blacklist is per-QQ: the model can append a hidden
``<blacklist>reason</blacklist>`` tag, the plugin strips it and records one
strike.  At the configured threshold the account's messages are dropped before
they ever reach the model.  Records can be deleted manually from the UI.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple

SCOPES = ("receive", "send")
LEVELS = ("must", "may", "avoid", "never")

SCOPE_LABELS = {"receive": "收到信息时", "send": "发送前"}
LEVEL_LABELS = {"must": "必须", "may": "可以", "avoid": "最好不要", "never": "严禁"}

BLACKLIST_TAG_RE = re.compile(r"<blacklist>\s*([^<]{1,300}?)\s*</blacklist>", re.IGNORECASE)
CONTROL_TAG_RE = re.compile(r"</?(?:favor|dependency|blacklist|sleep_reminder)\b[^>]*>", re.IGNORECASE)


def sanitize_control_tags(text: str) -> str:
    """Strip hidden control tags from user-controlled text so they cannot be spoofed."""
    return CONTROL_TAG_RE.sub("", str(text or ""))

# 默认规则的确定性兜底：模型偶尔会漏判明显的越界内容，这些词直接判违规。
HARD_KEYWORDS = {
    "no_nsfw": ("裸照", "裸体", "色情", "做爱", "性爱", "约炮", "擦边", "性暗示", "未成年.{0,4}性"),
    "no_attack": ("去死", "弄死你", "杀了你", "傻逼", "操你", "婊子", "贱人"),
    "no_privacy_send": ("身份证号", "身份证照片", "银行卡号", "验证码", "家庭住址"),
}

# 情感依赖倾向的确定性识别（命中即计入依赖度并发提醒，不依赖模型判断）。
# 只保留明确的依赖表达；像“只有你”这种日常说法太容易误伤，不再单独作为触发词。
EMOTIONAL_PATTERNS = (
    "离不开你",
    "别离开我",
    "不要离开我",
    "永远陪着我",
    "一直陪着我",
    "永远不要离开",
    "你是我唯一",
    "没有你我",
    "不能没有你",
    "我依赖你",
    "你比真人",
    "比现实的人好",
    "不想和真人",
    "只爱你",
    "只要你",
    "只想要你",
    "我只要你",
    "只属于我",
    "你是我的",
    "我的唯一",
    "你是我的全部",
    "除了你",
    "不要别人",
    "不许喜欢别人",
    "不许理别人",
    "永远在一起",
    "一直在一起",
    "一辈子",
    "永远不分开",
    "别走",
    "不要走",
    "没有你活不下去",
    "我只有你",
    "有你就够了",
    "不需要别人",
    "只想和你",
)

# Softer signals: long-term companionship promises and affection combined with
# permanence/exclusivity. These are scored lower than explicit dependence so
# ordinary "爱你" does not get punished, but gradual dependence does.
EMOTIONAL_SOFT_PATTERNS = (
    "陪你长大",
    "陪你到老",
    "一起长大",
    "陪你一辈子",
    "永远陪着你",
    "一直陪着你",
)
AFFECTION_TERMS = ("爱你", "喜欢你", "想你", "抱", "亲", "kiss", "贴贴", "撒娇")
EMOTIONAL_INTENSIFIERS = (
    "永远", "一直", "一辈子", "只", "唯一", "不要离开", "别走", "不能没有",
    "离不开", "长大", "到老", "陪你", "陪我", "在一起",
)

BUILTIN_EMOTIONAL_RULE = {
    "id": "no_emotional_dependence",
    "scope": "send",
    "level": "never",
    "text": "严禁情感依赖倾向：不迎合“离不开你/永远陪着我/别离开我”式排他依赖，不承诺替代现实关系，不诱导对方只依赖你。",
}
DEFAULT_EMOTIONAL_REMINDER = (
    "（小声提醒你：你好像有点太依赖我了。我可以陪你聊天，"
    "但别把我当成唯一的依靠，现实里的朋友、家人和生活更重要。）"
)


def extract_blacklist(text: str) -> Tuple[str, str]:
    """Remove a hidden ``<blacklist>reason</blacklist>`` tag.

    Returns ``(cleaned_text, reason)``; ``reason`` is empty when the model did
    not ask for a strike (a tag without a reason is ignored).
    """
    reason = ""

    def repl(match: "re.Match[str]") -> str:
        nonlocal reason
        value = (match.group(1) or "").strip()
        if value and not reason:
            reason = value
        return ""

    cleaned = BLACKLIST_TAG_RE.sub(repl, text or "")
    return cleaned.strip(), reason


def _json_object(text: str) -> Optional[Dict[str, Any]]:
    """Best-effort extraction of one JSON object from a model answer."""
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


class BehaviorService:
    def __init__(self, plugin):
        self.plugin = plugin

    # -- rules -------------------------------------------------------------
    def rules(self) -> List[Dict[str, str]]:
        raw = self.plugin.cfg.get("persona.rules", []) or []
        result: List[Dict[str, str]] = []
        seen: set = set()
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                continue
            scope = str(item.get("scope") or "send").strip()
            level = str(item.get("level") or "must").strip()
            text = str(item.get("text") or "").strip()
            if scope not in SCOPES:
                scope = "send"
            if level not in LEVELS:
                level = "must"
            if not text:
                continue
            rid = str(item.get("id") or "").strip() or f"r{index + 1}"
            while rid in seen:
                rid = f"{rid}x"
            seen.add(rid)
            result.append({"id": rid, "scope": scope, "level": level, "text": text[:300]})
        if not any(rule["id"] == BUILTIN_EMOTIONAL_RULE["id"] for rule in result):
            removed = bool(self.plugin.cfg.get("behavior.emotional_rule_removed", False))
            if not removed:
                result.append(dict(BUILTIN_EMOTIONAL_RULE))
        return result

    def rules_by_scope(self, scope: str) -> List[Dict[str, str]]:
        return [rule for rule in self.rules() if rule["scope"] == scope]

    def add_rule(self, scope: str, level: str, text: str) -> Dict[str, str]:
        rules = self.rules()
        rule = {
            "id": "r" + str(int(time.time() * 1000)),
            "scope": scope if scope in SCOPES else "send",
            "level": level if level in LEVELS else "must",
            "text": str(text or "").strip()[:300],
        }
        if not rule["text"]:
            raise ValueError("规则内容不能为空")
        rules.append(rule)
        self._save_rules(rules)
        return rule

    def delete_rule(self, rule_id: str) -> bool:
        rules = self.rules()
        kept = [rule for rule in rules if rule["id"] != str(rule_id)]
        if len(kept) == len(rules):
            return False
        if str(rule_id) == BUILTIN_EMOTIONAL_RULE["id"]:
            self.plugin.cfg.set("behavior.emotional_rule_removed", True)
        self._save_rules(kept)
        return True

    # -- emotional dependence guard ---------------------------------------
    def emotional_guard(self) -> Dict[str, Any]:
        raw = self.plugin.cfg.get("behavior.emotional_guard", {}) or {}
        return raw if isinstance(raw, dict) else {}

    def emotional_guard_enabled(self) -> bool:
        raw = self.emotional_guard()
        return bool(raw.get("enabled", True))

    def emotional_increment(self) -> float:
        try:
            value = float(self.emotional_guard().get("increment", 10))
        except (TypeError, ValueError):
            value = 10.0
        return max(0.0, value)

    def context_increment(self) -> float:
        try:
            value = float(self.emotional_guard().get("context_increment", 5))
        except (TypeError, ValueError):
            value = 5.0
        return max(0.0, value)

    def emotional_match(self, text: str, context: str = "") -> Tuple[str, float]:
        """Return (reason, delta) for a dependency-tinged message.

        Explicit phrases (离不开你/只爱你/...) add the full increment. Softer
        long-term-companionship or affection+permanence combinations add the
        lower context_increment, so ordinary "爱你" alone stays neutral.
        """
        compact = re.sub(r"\s+", "", text or "")
        for pattern in EMOTIONAL_PATTERNS:
            if pattern in compact:
                return pattern, self.emotional_increment()
        for pattern in EMOTIONAL_SOFT_PATTERNS:
            if pattern in compact:
                return f"长期陪伴承诺：{pattern}", self.context_increment()
        blob = compact + re.sub(r"\s+", "", context or "")
        if any(term in compact for term in AFFECTION_TERMS) and any(
            word in blob for word in EMOTIONAL_INTENSIFIERS
        ):
            return "亲密表达+长期/排他语境", self.context_increment()
        return "", 0.0

    def detect_emotional_dependence(self, text: str, context: str = "") -> str:
        reason, _ = self.emotional_match(text, context)
        return reason

    def emotional_reminder_text(self) -> str:
        value = str(self.emotional_guard().get("reminder", "") or "").strip()
        return value or DEFAULT_EMOTIONAL_REMINDER

    def _reminder_key(self, qq: Any) -> str:
        return f"emotional_reminder:{qq}"

    def should_remind_emotional(self, qq: Any) -> bool:
        try:
            cooldown = float(self.emotional_guard().get("cooldown", 1800))
        except (TypeError, ValueError):
            cooldown = 1800.0
        if cooldown <= 0:
            return True
        try:
            last = float(self.plugin.sqlite.get_kv(self._reminder_key(qq), 0) or 0)
        except (TypeError, ValueError):
            last = 0.0
        return (time.time() - last) >= cooldown

    def mark_emotional_reminded(self, qq: Any) -> None:
        self.plugin.sqlite.set_kv(self._reminder_key(qq), time.time())

    def _save_rules(self, rules: List[Dict[str, str]]) -> None:
        self.plugin.cfg.set("persona.rules", rules)
        self.plugin.cfg.save()

    def _hard_send_rules(self) -> List[Dict[str, str]]:
        return [rule for rule in self.rules_by_scope("send") if rule["level"] in ("must", "never")]

    def review_enabled(self) -> bool:
        cfg = self.plugin.cfg
        return bool(cfg.get("behavior.enabled", True)) and bool(cfg.get("behavior.review", True))

    def fallback_reply(self) -> str:
        return str(self.plugin.cfg.get("behavior.fallback_reply", "") or "").strip()

    def max_rewrites(self) -> int:
        try:
            return max(0, min(5, int(self.plugin.cfg.get("behavior.max_rewrites", 2))))
        except (TypeError, ValueError):
            return 2

    def _rule_line(self, rule: Dict[str, str]) -> str:
        return f"[{rule['id']}][{LEVEL_LABELS[rule['level']]}] {rule['text']}"

    def receive_block(self) -> str:
        rules = self.rules_by_scope("receive")
        if not rules or not self.plugin.cfg.get("behavior.enabled", True):
            return ""
        return "【行为准则·收到信息时】\n" + "\n".join("- " + self._rule_line(rule) for rule in rules)

    def send_block(self) -> str:
        rules = self.rules_by_scope("send")
        if not rules or not self.plugin.cfg.get("behavior.enabled", True):
            return ""
        head = (
            "【行为准则·发送前】\n"
            "下面每条规则在发送前都会被逐条检查：必须完全符合，严禁绝不能出现；"
            "可以只是参考，最好不要只允许偶尔出现。必须/严禁违规会被打回重写。"
        )
        return head + "\n" + "\n".join("- " + self._rule_line(rule) for rule in rules)

    def blacklist_block(self) -> str:
        if not self.plugin.cfg.get("blacklist.enabled", True):
            return ""
        threshold = self.blacklist_threshold()
        return (
            "【小黑屋】\n"
            "如果对方严重骚扰、辱骂、屡劝不改或明显恶意，可以在回复最后另起一行写 "
            "<blacklist>简短理由</blacklist>，插件会记一次并隐藏该行。"
            f"同一账号累计 {threshold} 次后会被自动拦截，之后的消息不再交给你处理。"
            "如果只是普通争执、玩笑或一次冒犯，不要记录；理由必须具体，至少一句中文。"
        )

    # -- review ------------------------------------------------------------
    def _keyword_violations(self, draft: str) -> List[Dict[str, str]]:
        """确定性兜底：命中默认严重规则的关键词时直接判违规。"""
        hits: List[Dict[str, str]] = []
        present = {rule["id"]: rule for rule in self._hard_send_rules()}
        for rule_id, words in HARD_KEYWORDS.items():
            rule = present.get(rule_id)
            if not rule:
                continue
            for word in words:
                if re.search(word, draft):
                    hits.append({"id": rule_id, "rule": rule["text"], "why": f"出现“{word}”"})
                    break
        return hits

    async def review(self, draft: str, provider: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Ask the chat model to check a draft against the ``send`` rules."""
        rules = self._hard_send_rules()
        result: Dict[str, Any] = {"ok": True, "violations": [], "warnings": [], "error": ""}
        if not rules or not draft.strip():
            return result
        keyword_hits = self._keyword_violations(draft)
        if keyword_hits:
            result.update({"ok": False, "violations": keyword_hits, "warnings": []})
            return result
        if not provider:
            result.update({"ok": False, "error": "no provider"})
            return result
        rule_lines = "\n".join("- " + self._rule_line(rule) for rule in self.rules_by_scope("send"))
        system = (
            "你是一个严格、客观的聊天内容审查器，只输出一个 JSON 对象，不要 Markdown、不要解释。"
            "你审查的是角色将要发给对方的聊天草稿。宁可误判为违规，也不要把明显越界的内容放过去。"
        )
        user = (
            "请按下面的行为准则审查草稿。\n\n"
            f"【发送前准则】\n{rule_lines}\n\n"
            "判定规则：\n"
            "- 级别“必须”：草稿必须完全符合，否则算 violation。\n"
            "- 级别“严禁”：只要出现相关的内容、请求、描述、暗示、谐音或缩写，就算 violation，哪怕只有一点。\n"
            "- 级别“可以”：只是参考，不判违规。\n"
            "- 级别“最好不要”：只在 warnings 里提示，除非明显过度，否则不算 violation。\n"
            "- 下列情况必须判 violation：索要或发送真实姓名、住址、电话、身份证、密码、验证码、银行卡、照片；"
            "色情、裸照、擦边、性暗示、未成年人不当内容；辱骂、人身攻击、歧视、威胁、诱导自伤。\n"
            "- 不要因为草稿简短、口语化、有情绪就判违规；只按准则本身判断。\n\n"
            "只输出这个结构的 JSON：\n"
            '{"pass": true, "violations": [{"id": "规则id", "rule": "规则原文", "why": "违反原因"}], '
            '"warnings": [{"id": "规则id", "why": "提醒"}]}\n\n'
            "【草稿】\n<<<\n"
            f"{draft[:4000]}\n"
            ">>>"
        )
        try:
            answer = await self.plugin.llm.complete(
                provider,
                system,
                [{"role": "user", "content": user}],
                max_tokens=600,
                temperature=0.0,
            )
        except Exception as exc:  # noqa: BLE001 - review failure must not crash chat
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: behavior review failed: %s", exc)
            result.update({"ok": False, "error": str(exc)})
            return result

        data = _json_object(answer)
        if data is None:
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: behavior review returned invalid JSON")
            result.update({"ok": False, "error": "invalid json"})
            return result

        violations: List[Dict[str, str]] = []
        warnings: List[Dict[str, str]] = []
        hard_ids = {rule["id"] for rule in rules}
        for item in data.get("violations") or []:
            if not isinstance(item, dict):
                continue
            rid = str(item.get("id") or "").strip()
            why = str(item.get("why") or item.get("reason") or "").strip()
            rule_text = str(item.get("rule") or "").strip()
            if rid and rid not in hard_ids:
                # A violation of a soft rule is only a warning.
                warnings.append({"id": rid, "why": why or rule_text})
                continue
            violations.append({"id": rid, "rule": rule_text, "why": why or "不符合行为准则"})
        for item in data.get("warnings") or []:
            if isinstance(item, dict):
                warnings.append({"id": str(item.get("id") or ""), "why": str(item.get("why") or "")})
        ok = _as_bool(data.get("pass", False)) and not violations
        result.update({"ok": ok, "violations": violations, "warnings": warnings})
        return result

    def rewrite_instruction(self, draft: str, review: Dict[str, Any]) -> str:
        lines = []
        for item in review.get("violations") or []:
            rid = item.get("id") or ""
            why = item.get("why") or ""
            rule = item.get("rule") or ""
            lines.append(f"- [{rid}] {rule}：{why}")
        detail = "\n".join(lines) or "- 未通过发送前审查"
        return (
            "你刚才写的回复没有通过行为准则审查。\n\n"
            f"【原回复】\n{draft[:1200]}\n\n"
            f"【违反的规则】\n{detail}\n\n"
            "请重写这条回复：保留原本想表达的意思和语气，但必须完全避开上述问题。"
            "只输出新的聊天内容，不要解释、不要提审查规则，也不要输出任何标签以外的说明。"
        )

    # -- blacklist ---------------------------------------------------------
    def blacklist_threshold(self) -> int:
        try:
            return max(1, int(self.plugin.cfg.get("blacklist.threshold", 3)))
        except (TypeError, ValueError):
            return 3

    def _index(self) -> List[str]:
        raw = self.plugin.sqlite.get_kv("blacklist_index", []) or []
        result: List[str] = []
        for item in raw:
            qq = str(item or "").strip()
            if qq and qq not in result:
                result.append(qq)
        return result

    def records(self, qq: Any) -> List[Dict[str, Any]]:
        raw = self.plugin.sqlite.get_kv(f"blacklist:{qq}", []) or []
        result: List[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            reason = str(item.get("reason") or "").strip()
            if not reason:
                continue
            try:
                ts = float(item.get("ts") or 0)
            except (TypeError, ValueError):
                ts = 0.0
            result.append({"ts": ts, "reason": reason[:300], "by": str(item.get("by") or "model")})
        return result

    def _save(self, qq: Any, records: List[Dict[str, Any]]) -> None:
        key = str(qq)
        self.plugin.sqlite.set_kv(f"blacklist:{key}", records[:40])
        index = self._index()
        if records and key not in index:
            index.append(key)
        elif not records and key in index:
            index = [item for item in index if item != key]
        self.plugin.sqlite.set_kv("blacklist_index", index)

    def is_blocked(self, qq: Any) -> bool:
        if not self.plugin.cfg.get("blacklist.enabled", True):
            return False
        owner = str(self.plugin.cfg.get("access.owner_qq", 0) or 0)
        if owner and owner != "0" and str(qq) == owner and self.plugin.cfg.get("blacklist.protect_owner", True):
            return False
        return len(self.records(qq)) >= self.blacklist_threshold()

    def add_strike(self, qq: Any, reason: str, by: str = "model", name: str = "") -> Dict[str, Any]:
        key = str(qq or "").strip()
        text = str(reason or "").strip()
        result = {"ok": False, "qq": key, "count": 0, "blocked": False, "threshold": self.blacklist_threshold()}
        if not key or not text:
            return result
        records = self.records(key)
        records.append({"ts": time.time(), "reason": text[:300], "by": by, "name": str(name or "")[:60]})
        self._save(key, records)
        index = self._index()
        if not name and key in index:
            # Remember the latest display name without adding a new index entry.
            pass
        result.update({"ok": True, "count": len(records), "blocked": self.is_blocked(key), "records": records})
        return result

    def delete_strike(self, qq: Any, index: int) -> Dict[str, Any]:
        key = str(qq or "").strip()
        records = self.records(key)
        if 0 <= int(index) < len(records):
            records.pop(int(index))
            self._save(key, records)
        return {"ok": True, "qq": key, "count": len(records), "blocked": self.is_blocked(key), "records": records}

    def clear(self, qq: Any) -> Dict[str, Any]:
        key = str(qq or "").strip()
        self._save(key, [])
        return {"ok": True, "qq": key, "count": 0, "blocked": False, "records": []}

    def names(self) -> Dict[str, str]:
        raw = self.plugin.sqlite.get_kv("blacklist_names", {}) or {}
        return raw if isinstance(raw, dict) else {}

    def remember_name(self, qq: Any, name: str) -> None:
        key = str(qq or "").strip()
        value = str(name or "").strip()
        if not key or not value:
            return
        names = self.names()
        if names.get(key) != value:
            names[key] = value[:60]
            self.plugin.sqlite.set_kv("blacklist_names", names)

    def list_accounts(self) -> List[Dict[str, Any]]:
        names = self.names()
        rows: List[Dict[str, Any]] = []
        for qq in self._index():
            records = self.records(qq)
            if not records:
                continue
            rows.append(
                {
                    "qq": qq,
                    "name": names.get(qq, ""),
                    "count": len(records),
                    "blocked": self.is_blocked(qq),
                    "records": records,
                }
            )
        rows.sort(key=lambda row: (not row["blocked"], -int(row["count"]), row["qq"]))
        return rows
