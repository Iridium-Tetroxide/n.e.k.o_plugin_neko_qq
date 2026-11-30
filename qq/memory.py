"""Group memory and personal (per-QQ, cross-conversation) memory."""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional

from ..core.util import message_preview, sender_label

SUMMARY_PROMPT = (
    "你在维护一个 QQ 聊天记忆库。请把下面这段聊天压缩成要点，供以后聊天时回忆。\n"
    "要求：\n"
    "1. 只记录之后可能有用的信息：人物称呼/关系、近况、约定、喜好、重要事件、情绪变化。\n"
    "2. 不要逐条复述，不要记录寒暄。\n"
    "3. group 不超过 160 字；people 里每个人不超过 60 字。\n"
    "4. 只输出 JSON，格式：{\"group\": \"...\", \"people\": {\"QQ号\": \"关于这个人的要点\"}}\n"
)


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    body = (text or "").strip()
    body = re.sub(r"^```(?:json)?", "", body).strip()
    body = re.sub(r"```$", "", body).strip()
    start = body.find("{")
    end = body.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(body[start : end + 1])
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


class MemoryService:
    def __init__(self, plugin):
        self.plugin = plugin
        self._summarizing: set = set()

    # -- raw storage -------------------------------------------------------
    def record(
        self,
        chat_type: str,
        chat_id: Any,
        text: str,
        qq: Any = "",
        name: str = "",
        role: str = "user",
        message_id: Any = "",
        media: Optional[List[str]] = None,
    ) -> None:
        self.plugin.sqlite.add_message(
            chat_type, chat_id, text, qq=qq, name=name, role=role, message_id=message_id, media=media
        )

    def wake(self, chat_type: str, chat_id: Any) -> None:
        self.plugin.sqlite.set_kv(f"wake:{chat_type}:{chat_id}", {"ts": time.time(), "at": time.time()})

    def last_wake(self, chat_type: str, chat_id: Any) -> float:
        raw = self.plugin.sqlite.get_kv(f"wake:{chat_type}:{chat_id}", None)
        if isinstance(raw, dict):
            try:
                return float(raw.get("ts") or 0)
            except (TypeError, ValueError):
                return 0.0
        return 0.0

    # -- windows -----------------------------------------------------------
    def window(self, chat_type: str, chat_id: Any, *, use_config: bool = True) -> List[Dict[str, Any]]:
        cfg = self.plugin.cfg
        mode = str(cfg.get("group_memory.mode", "messages") or "messages")
        msg_limit = int(cfg.get("group_memory.messages", 30) or 30)
        char_limit = int(cfg.get("group_memory.chars", 200) or 200)
        woke = self.last_wake(chat_type, chat_id)
        rows = self.plugin.sqlite.messages_after(chat_type, chat_id, woke) if woke else []
        if not rows:
            fallback = 60 if msg_limit in (0, -1) else max(msg_limit, 1)
            rows = self.plugin.sqlite.recent_messages(chat_type, chat_id, fallback)
        if not use_config:
            return rows[-max(1, msg_limit):]
        if msg_limit == -1 or char_limit == -1:
            return []
        if mode == "chars":
            if char_limit == 0:
                return rows
            picked: List[Dict[str, Any]] = []
            total = 0
            for row in reversed(rows):
                text = str(row.get("text") or "")
                total += len(text)
                picked.append(row)
                if total >= char_limit:
                    break
            return list(reversed(picked))
        if msg_limit == 0:
            return rows
        return rows[-max(1, msg_limit):]

    def transcript(self, rows: List[Dict[str, Any]], bot_name: str = "你") -> str:
        lines: List[str] = []
        for row in rows:
            text = message_preview(str(row.get("text") or ""), 300)
            if not text:
                continue
            if row.get("role") == "assistant":
                lines.append(f"{bot_name}: {text}")
            else:
                lines.append(f"{sender_label(str(row.get('name') or ''), row.get('qq'))}: {text}")
        return "\n".join(lines)

    # -- notes -------------------------------------------------------------
    def add_note(self, scope: str, scope_id: Any, text: str, kind: str = "note") -> int:
        return self.plugin.sqlite.add_memory(scope, str(scope_id), text, kind=kind)

    def group_notes(self, chat_id: Any, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        limit = limit or int(self.plugin.cfg.get("group_memory.recall_count", 6) or 6)
        return self.plugin.sqlite.list_memories("group", str(chat_id), max(1, limit))

    def personal_notes(self, qq: Any, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        if not qq or not self.plugin.cfg.get("personal_memory.enabled", True):
            return []
        limit = limit or int(self.plugin.cfg.get("personal_memory.recall_count", 6) or 6)
        return self.plugin.sqlite.list_memories("personal", str(qq), max(1, limit))

    def personal_recent(self, qq: Any, limit: int = 8) -> List[Dict[str, Any]]:
        if not qq or not self.plugin.cfg.get("personal_memory.enabled", True):
            return []
        return self.plugin.sqlite.user_messages(qq, limit)

    def delete_note(self, memory_id: int) -> None:
        self.plugin.sqlite.delete_memory(memory_id)

    def clear(self, scope: str, scope_id: Any) -> None:
        self.plugin.sqlite.clear_memories(scope, str(scope_id))

    def update_note(self, memory_id: int, text: str) -> bool:
        return bool(self.plugin.sqlite.update_memory(int(memory_id), text))

    def overview(self, limit: int = 1000) -> Dict[str, Any]:
        """All memories, grouped by the conversation they belong to."""
        rows = self.plugin.sqlite.list_all_memories(limit)
        groups: Dict[tuple, Dict[str, Any]] = {}
        for row in rows:
            key = (str(row.get("scope") or ""), str(row.get("scope_id") or ""))
            group = groups.get(key)
            if group is None:
                scope_type, scope_id = key
                if scope_type == "group":
                    label = f"群 {scope_id}"
                else:
                    name = self.plugin.sqlite.latest_name(scope_id)
                    label = f"QQ {scope_id}" + (f" · {name}" if name else "")
                group = {
                    "scope": scope_type,
                    "scope_id": scope_id,
                    "label": label,
                    "count": 0,
                    "items": [],
                }
                groups[key] = group
            group["count"] += 1
            group["items"].append(
                {
                    "id": row.get("id"),
                    "text": row.get("text"),
                    "kind": row.get("kind") or "note",
                    "ts": row.get("ts"),
                }
            )
        ordered = sorted(groups.values(), key=lambda g: (-int(g.get("count") or 0), g.get("label") or ""))
        return {"groups": ordered, "count": len(rows)}

    # -- prompt blocks -----------------------------------------------------
    def prompt_blocks(self, chat_type: str, chat_id: Any, qq: Any) -> List[str]:
        blocks: List[str] = []
        if chat_type == "group":
            notes = self.group_notes(chat_id)
            if notes:
                text = "；".join(str(n.get("text") or "") for n in reversed(notes))
                blocks.append(f"【群聊记忆】{text}")
        if self.plugin.cfg.get("personal_memory.enabled", True):
            notes = self.personal_notes(qq)
            if notes:
                text = "；".join(str(n.get("text") or "") for n in reversed(notes))
                blocks.append(f"【对这个人的个人记忆】{text}")
            recent = self.personal_recent(qq, 5)
            if recent:
                joined = "；".join(
                    f"{time.strftime('%m-%d', time.localtime(float(r.get('ts') or 0)))} {message_preview(str(r.get('text') or ''), 80)}"
                    for r in recent
                )
                blocks.append(f"【这个人最近说过的话（跨会话）】{joined}")
        return blocks

    # -- summarisation -----------------------------------------------------
    def maybe_summarize(self, chat_type: str, chat_id: Any) -> None:
        """Best-effort background consolidation; never blocks message handling."""
        every = int(self.plugin.cfg.get("group_memory.summary_every", 60) or 60)
        if every <= 0:
            return
        key = f"{chat_type}:{chat_id}"
        if key in self._summarizing:
            return
        cursor = self.plugin.sqlite.get_kv(f"summary_cursor:{key}", 0) or 0
        rows = self.plugin.sqlite.recent_messages(chat_type, chat_id, 200)
        pending = [r for r in rows if int(r.get("id") or 0) > int(cursor)]
        if len(pending) < every:
            return
        self._summarizing.add(key)
        try:
            import asyncio

            asyncio.create_task(self._summarize(key, chat_type, chat_id, pending))
        finally:
            pass

    async def _summarize(self, key: str, chat_type: str, chat_id: Any, rows: List[Dict[str, Any]]) -> None:
        try:
            provider = self.plugin.llm.resolve(chat_type, chat_id)
            if not provider:
                return
            transcript = self.transcript(rows, bot_name="我")
            if len(transcript) > 6000:
                transcript = transcript[-6000:]
            answer = await self.plugin.llm.ask(
                SUMMARY_PROMPT,
                transcript,
                provider=provider,
                max_tokens=500,
                temperature=0.3,
                purpose="summary",
            )
            data = _extract_json(answer)
            if data:
                group_text = str(data.get("group") or "").strip()
                if group_text:
                    self.add_note("group", chat_id, group_text, kind="summary")
                people = data.get("people") or {}
                if isinstance(people, dict):
                    for qq, text in people.items():
                        text = str(text or "").strip()
                        if text and str(qq).isdigit():
                            self.add_note("personal", str(qq), text, kind="summary")
            elif answer.strip():
                self.add_note("group", chat_id, answer.strip()[:300], kind="summary")
            last_id = max(int(r.get("id") or 0) for r in rows)
            self.plugin.sqlite.set_kv(f"summary_cursor:{key}", last_id)
        except Exception as exc:  # noqa: BLE001
            if self.plugin.logger:
                self.plugin.logger.debug("neko_qq: summarise failed: %s", exc)
        finally:
            self._summarizing.discard(key)

    # -- stats -------------------------------------------------------------
    def stats(self) -> Dict[str, Any]:
        return {
            "messages": self.plugin.sqlite.count_messages(),
            "group_scopes": self.plugin.sqlite.all_memory_scopes("group"),
            "personal_scopes": self.plugin.sqlite.all_memory_scopes("personal"),
        }
