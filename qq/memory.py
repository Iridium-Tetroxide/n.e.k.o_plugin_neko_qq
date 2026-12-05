"""Group memory and personal (per-QQ, cross-conversation) memory."""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional

from ..core.util import fmt_ts, message_preview, sender_label

SUMMARY_PROMPT = (
    "你在维护一个 QQ 聊天记忆库。请把下面这段聊天压缩成要点，供以后聊天时回忆。\n"
    "要求：\n"
    "1. 只记录之后可能有用的信息：人物称呼/关系、近况、约定、喜好、重要事件、情绪变化。\n"
    "2. 不要逐条复述，不要记录寒暄。\n"
    "3. group 不超过 160 字；people 里每个人不超过 60 字。\n"
    "4. 只输出 JSON，格式：{\"group\": \"...\", \"people\": {\"QQ号\": \"关于这个人的要点\"}}\n"
)

COMPRESS_PROMPT = (
    "你在整理 QQ 聊天记忆库里的旧记忆。把下面多条旧记忆合并成一条更短、但不丢信息的归档记忆。\n"
    "要求：\n"
    "1. 保留：人物称呼与关系、喜好和厌恶、约定与计划、重要事件、近况、没做完的事、说话习惯。\n"
    "2. 丢掉：寒暄、重复、一次性的情绪、没有后续的闲聊。\n"
    "3. 用中文陈述句，按人物或主题归类，最多 6 条要点，每条尽量短。\n"
    "4. 不要分点符号以外的格式，不要 JSON、XML、代码块，不要提自己是 AI。\n"
    "5. 总长度不超过 {limit} 字。\n"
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

    # -- automatic compression -------------------------------------------
    def _compress_opts(self, scope: str) -> Dict[str, Any]:
        cfg = self.plugin.cfg
        enabled = bool(cfg.get("memory_compress.enabled", True))
        if scope == "group":
            enabled = enabled and bool(cfg.get("memory_compress.group_enabled", True))
            threshold = int(cfg.get("memory_compress.group_threshold", 24) or 24)
            keep = int(cfg.get("memory_compress.group_keep", 6) or 6)
        else:
            enabled = enabled and bool(cfg.get("memory_compress.person_enabled", True))
            threshold = int(cfg.get("memory_compress.person_threshold", 12) or 12)
            keep = int(cfg.get("memory_compress.person_keep", 4) or 4)
        return {
            "enabled": enabled,
            "threshold": max(3, threshold),
            "keep": max(0, keep),
            "max_chars": max(80, min(800, int(cfg.get("memory_compress.max_chars", 240) or 240))),
            "interval_hours": max(1, min(168, int(cfg.get("memory_compress.interval_hours", 12) or 12))),
        }

    def _compress_too_soon(self, scope: str, scope_id: Any, opts: Dict[str, Any]) -> bool:
        last = float(self.plugin.sqlite.get_kv(f"memory:compress:ts:{scope}:{scope_id}", 0) or 0)
        return bool(last and time.time() - last < opts["interval_hours"] * 3600)

    async def _compress_text(self, lines: List[str], max_chars: int) -> str:
        body = "\n".join(lines)[-6000:]
        prompt = COMPRESS_PROMPT.format(limit=max_chars)
        answer = await self.plugin.llm.ask(
            prompt,
            body,
            max_tokens=500,
            temperature=0.2,
            purpose="compress",
        )
        return (answer or "").strip()

    async def compress_scope(
        self, scope: str, scope_id: Any, force: bool = False
    ) -> Dict[str, Any]:
        """Merge old notes of one scope into a single archive note."""
        opts = self._compress_opts(scope)
        scope_id = str(scope_id)
        if not opts["enabled"] and not force:
            return {"ok": False, "skipped": "disabled", "scope": scope, "scope_id": scope_id}
        if not force and self._compress_too_soon(scope, scope_id, opts):
            return {"ok": False, "skipped": "cooldown", "scope": scope, "scope_id": scope_id}
        notes = self.plugin.sqlite.memories_asc(scope, scope_id, limit=400)
        before = len(notes)
        if before <= opts["threshold"] and not force:
            return {"ok": False, "skipped": "below-threshold", "scope": scope, "scope_id": scope_id, "before": before}
        keep = min(opts["keep"], max(0, before - 2))
        old = notes[: max(0, before - keep)]
        if len(old) < 2:
            return {"ok": False, "skipped": "too-few", "scope": scope, "scope_id": scope_id, "before": before}
        try:
            lines = []
            for row in old:
                text = (row.get("text") or "").strip().replace("\n", " ")
                if text:
                    lines.append(f"- [{fmt_ts(row.get('ts'))}] {text[:300]}")
            if not lines:
                return {"ok": False, "skipped": "empty", "scope": scope, "scope_id": scope_id}
            chunks: List[List[str]] = []
            current: List[str] = []
            size = 0
            for line in lines:
                if current and size + len(line) > 3800:
                    chunks.append(current)
                    current, size = [], 0
                current.append(line)
                size += len(line)
            if current:
                chunks.append(current)
            parts = []
            for chunk in chunks:
                part = await self._compress_text(chunk, opts["max_chars"])
                if part:
                    parts.append(part)
            if not parts:
                return {"ok": False, "error": "模型没有返回内容", "scope": scope, "scope_id": scope_id}
            merged = parts[0] if len(parts) == 1 else await self._compress_text(parts, opts["max_chars"])
            merged = (merged or "").strip()[: opts["max_chars"]]
            if not merged:
                return {"ok": False, "error": "整理结果为空", "scope": scope, "scope_id": scope_id}
            self.plugin.sqlite.replace_memories(scope, scope_id, [int(r["id"]) for r in old], merged)
            now = time.time()
            self.plugin.sqlite.set_kv(f"memory:compress:ts:{scope}:{scope_id}", now)
            result = {
                "ok": True,
                "scope": scope,
                "scope_id": scope_id,
                "before": before,
                "after": before - len(old) + 1,
                "merged": len(old),
                "text": merged,
            }
            self.plugin.sqlite.set_kv("memory:compress:last", {**result, "ts": now})
            if self.plugin.logger:
                self.plugin.logger.info(
                    "neko_qq: memory compressed %s:%s %s -> %s notes",
                    scope,
                    scope_id,
                    before,
                    result["after"],
                )
            return result
        except Exception as exc:  # noqa: BLE001
            if self.plugin.logger:
                self.plugin.logger.warning("neko_qq: memory compress failed %s:%s: %s", scope, scope_id, exc)
            return {"ok": False, "error": str(exc), "scope": scope, "scope_id": scope_id}

    async def compress_all(self, mode: str = "all", force: bool = False) -> Dict[str, Any]:
        """Compress every scope that is over its threshold (bounded per run)."""
        cfg = self.plugin.cfg
        mode = mode if mode in ("group", "personal", "all") else "all"
        batch = max(1, min(100, int(cfg.get("memory_compress.batch_scopes", 20) or 20)))
        scopes: List[tuple] = []
        if (mode in ("group", "all") and self._compress_opts("group")["enabled"]) or (force and mode in ("group", "all")):
            scopes += [("group", row["scope_id"], int(row.get("count") or 0)) for row in self.plugin.sqlite.all_memory_scopes("group")]
        if (mode in ("personal", "all") and self._compress_opts("personal")["enabled"]) or (
            force and mode in ("personal", "all")
        ):
            scopes += [
                ("personal", row["scope_id"], int(row.get("count") or 0))
                for row in self.plugin.sqlite.all_memory_scopes("personal")
            ]
        scopes.sort(key=lambda item: item[2], reverse=True)
        results = []
        for scope, scope_id, _count in scopes[:batch]:
            results.append(await self.compress_scope(scope, scope_id, force=force))
        merged = sum(1 for item in results if item.get("ok"))
        saved = sum(
            max(0, int(item.get("before", 0)) - int(item.get("after", 0)))
            for item in results
            if item.get("ok")
        )
        summary = {
            "ok": True,
            "mode": mode,
            "scopes": len(results),
            "merged_scopes": merged,
            "saved_notes": saved,
            "results": results,
        }
        self.plugin.sqlite.set_kv("memory:compress:run", {**summary, "ts": time.time(), "results": results[:10]})
        return summary

    def compress_status(self) -> Dict[str, Any]:
        last = self.plugin.sqlite.get_kv("memory:compress:last", {}) or {}
        run = self.plugin.sqlite.get_kv("memory:compress:run", {}) or {}
        return {
            "enabled": bool(self.plugin.cfg.get("memory_compress.enabled", True)),
            "group": self._compress_opts("group"),
            "personal": self._compress_opts("personal"),
            "last": last,
            "run": run,
        }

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
