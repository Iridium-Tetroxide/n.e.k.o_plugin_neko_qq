"""Bilibili: browse with SESSDATA, optionally like and leave a short comment."""
from __future__ import annotations

import asyncio
import random
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import aiohttp

from ..core.util import fmt_ts

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class BiliService:
    def __init__(self, plugin):
        self.plugin = plugin
        self._session: Optional[aiohttp.ClientSession] = None
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self.last_error = ""
        self.last_run: Dict[str, Any] = {}

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="neko_qq_bili")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    # -- transport ---------------------------------------------------------
    def headers(self) -> Dict[str, str]:
        cfg = self.plugin.cfg
        cookies = []
        for key, path in (
            ("SESSDATA", "bili.sessdata"),
            ("bili_jct", "bili.bili_jct"),
            ("buvid3", "bili.buvid3"),
        ):
            value = str(cfg.get(path, "") or "").strip()
            if value:
                cookies.append(f"{key}={value}")
        return {
            "user-agent": UA,
            "referer": "https://www.bilibili.com/",
            "accept": "application/json, text/plain, */*",
            "accept-language": "zh-CN,zh;q=0.9",
            "cookie": "; ".join(cookies),
            "origin": "https://www.bilibili.com",
        }

    async def _get(self, url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        session = await self._http()
        try:
            async with session.get(
                url, params=params, headers=self.headers(), timeout=aiohttp.ClientTimeout(total=25)
            ) as resp:
                data = await resp.json(content_type=None)
        except aiohttp.ClientError as exc:
            raise RuntimeError(f"B站网络错误: {exc}") from exc
        except ValueError as exc:
            raise RuntimeError("B站返回了非 JSON 内容") from exc
        if not isinstance(data, dict):
            raise RuntimeError("B站返回格式异常")
        if data.get("code") not in (0, None):
            code = data.get("code")
            if code == -101:
                raise RuntimeError("B站未登录：请填写有效的 SESSDATA")
            raise RuntimeError(f"B站接口错误 code={code} {data.get('message') or ''}")
        return data

    async def _post(self, url: str, data: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self.plugin.cfg
        csrf = str(cfg.get("bili.bili_jct", "") or "").strip()
        if not csrf:
            raise RuntimeError("B站写操作需要 bili_jct（在浏览器 cookie 里）")
        payload = dict(data)
        payload["csrf"] = csrf
        session = await self._http()
        try:
            async with session.post(
                url,
                data=payload,
                headers={**self.headers(), "content-type": "application/x-www-form-urlencoded"},
                timeout=aiohttp.ClientTimeout(total=25),
            ) as resp:
                result = await resp.json(content_type=None)
        except (aiohttp.ClientError, ValueError) as exc:
            raise RuntimeError(f"B站请求失败: {exc}") from exc
        if not isinstance(result, dict):
            raise RuntimeError("B站返回格式异常")
        if result.get("code") not in (0, None):
            raise RuntimeError(f"B站接口错误 code={result.get('code')} {result.get('message') or ''}")
        return result

    # -- api ---------------------------------------------------------------
    async def nav(self) -> Dict[str, Any]:
        data = await self._get("https://api.bilibili.com/x/web-interface/nav")
        info = data.get("data") or {}
        return {
            "logged_in": bool(info.get("isLogin")),
            "uname": info.get("uname", ""),
            "mid": info.get("mid"),
            "level": (info.get("level_info") or {}).get("current_level"),
        }

    async def popular(self, limit: int = 10) -> List[Dict[str, Any]]:
        data = await self._get(
            "https://api.bilibili.com/x/web-interface/popular",
            {"ps": max(1, min(50, limit)), "pn": 1},
        )
        items = ((data.get("data") or {}).get("list") or [])
        return [self._normalize(item) for item in items if isinstance(item, dict)]

    async def ranking(self, limit: int = 10) -> List[Dict[str, Any]]:
        data = await self._get(
            "https://api.bilibili.com/x/web-interface/ranking/v2",
            {"rid": 0, "type": "all"},
        )
        items = ((data.get("data") or {}).get("list") or [])
        return [self._normalize(item) for item in items[: max(1, limit)] if isinstance(item, dict)]

    async def search(self, keyword: str, limit: int = 10) -> List[Dict[str, Any]]:
        try:
            data = await self._get(
                "https://api.bilibili.com/x/web-interface/search/type",
                {"search_type": "video", "keyword": keyword, "page": 1},
            )
            items = ((data.get("data") or {}).get("result") or [])
            found = [self._normalize(item) for item in items[: max(1, limit)] if isinstance(item, dict)]
            if found:
                return found
        except RuntimeError:
            pass
        # Search needs wbi signing now; fall back to popular filtered by keyword.
        popular = await self.popular(50)
        needle = keyword.lower()
        matched = [
            item for item in popular
            if needle in (item.get("title") or "").lower() or needle in (item.get("description") or "").lower()
        ]
        return (matched or popular)[: max(1, limit)]

    async def video(self, bvid: str) -> Dict[str, Any]:
        data = await self._get("https://api.bilibili.com/x/web-interface/view", {"bvid": bvid})
        return self._normalize(data.get("data") or {})

    async def comments(self, aid: int, limit: int = 10) -> List[Dict[str, Any]]:
        data = await self._get(
            "https://api.bilibili.com/x/v2/reply",
            {"type": 1, "oid": aid, "sort": 2, "ps": max(1, min(20, limit)), "pn": 1},
        )
        replies = ((data.get("data") or {}).get("replies") or [])
        rows = []
        for reply in replies[: max(1, limit)]:
            if not isinstance(reply, dict):
                continue
            member = reply.get("member") or {}
            rows.append(
                {
                    "name": member.get("uname", ""),
                    "content": ((reply.get("content") or {}).get("message") or "").strip(),
                    "like": int(reply.get("like") or 0),
                }
            )
        return rows

    async def like(self, aid: int) -> Dict[str, Any]:
        return await self._post(
            "https://api.bilibili.com/x/web-interface/archive/like", {"aid": aid, "like": 1}
        )

    async def reply(self, aid: int, message: str) -> Dict[str, Any]:
        text = re.sub(r"\s+", " ", message or "").strip()
        if not text:
            raise RuntimeError("评论内容为空")
        if len(text) > 80:
            text = text[:80]
        return await self._post(
            "https://api.bilibili.com/x/v2/reply/add", {"type": 1, "oid": aid, "message": text}
        )

    @staticmethod
    def _normalize(item: Dict[str, Any]) -> Dict[str, Any]:
        stat = item.get("stat") or {}
        owner = item.get("owner") or {}
        return {
            "bvid": item.get("bvid") or item.get("arcurl", ""),
            "aid": item.get("aid") or item.get("id"),
            "title": re.sub(r"<[^>]+>", "", str(item.get("title") or "")),
            "description": re.sub(r"<[^>]+>", "", str(item.get("desc") or item.get("description") or "")),
            "up": owner.get("name") or item.get("author") or "",
            "duration": item.get("duration"),
            "views": stat.get("view") or item.get("play") or 0,
            "likes": stat.get("like") or item.get("like") or 0,
            "url": f"https://www.bilibili.com/video/{item.get('bvid')}" if item.get("bvid") else "",
        }

    # -- automatic browsing ------------------------------------------------
    def _next_ts(self) -> float:
        try:
            return float(self.plugin.sqlite.get_kv("bili_next_ts", 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def _schedule_next(self) -> None:
        cfg = self.plugin.cfg
        hours = max(1.0, float(cfg.get("bili.interval_hours", 6) or 6))
        target = time.time() + hours * 3600 * random.uniform(0.85, 1.15)
        # Keep the next run inside waking hours.
        stamp = datetime.fromtimestamp(target)
        if stamp.hour < 8:
            stamp = stamp.replace(hour=9, minute=random.randint(0, 40), second=0)
            target = stamp.timestamp()
        self.plugin.sqlite.set_kv("bili_next_ts", target)

    async def _loop(self) -> None:
        await asyncio.sleep(60)
        while not self._stop.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: bili tick failed: %s", exc)
            await asyncio.sleep(600)

    async def tick(self) -> None:
        cfg = self.plugin.cfg
        if not cfg.get("bili.auto_browse", False) or cfg.get("dry_run", False):
            return
        if not str(cfg.get("bili.sessdata", "") or "").strip():
            return
        max_runs = int(cfg.get("bili.max_runs_per_day", 3) or 0)
        if max_runs < 0:
            return
        if max_runs > 0 and self.plugin.sqlite.count_bili_today("run") >= max_runs:
            return
        if time.time() < self._next_ts():
            return
        await self.run_once()
        self._schedule_next()

    async def run_once(self) -> Dict[str, Any]:
        cfg = self.plugin.cfg
        provider = self.plugin.llm.global_provider()
        per_run = max(1, int(cfg.get("bili.per_run", 3) or 3))
        keywords = [str(k).strip() for k in cfg.get("bili.keywords", []) or [] if str(k).strip()]
        videos: List[Dict[str, Any]] = []
        if keywords:
            for keyword in keywords[:2]:
                try:
                    videos.extend(await self.search(keyword, per_run))
                except Exception as exc:  # noqa: BLE001
                    self.last_error = str(exc)
        if not videos:
            try:
                videos = await self.popular(per_run * 3)
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                raise
        random.shuffle(videos)
        picked: List[Dict[str, Any]] = []
        seen = set()
        for item in videos:
            bvid = str(item.get("bvid") or "")
            if not bvid or bvid in seen:
                continue
            seen.add(bvid)
            picked.append(item)
            if len(picked) >= per_run:
                break
        results = []
        for item in picked:
            entry: Dict[str, Any] = {"video": item, "liked": False, "commented": False}
            aid = item.get("aid")
            try:
                if cfg.get("bili.like", False) and aid:
                    await self.like(int(aid))
                    entry["liked"] = True
                    self.plugin.sqlite.log_bili("like", item.get("bvid", ""), item.get("title", ""))
                if cfg.get("bili.comment", False) and aid and provider:
                    max_comments = int(cfg.get("bili.max_comments_per_day", 3) or 0)
                    if max_comments < 0 or (max_comments > 0 and self.plugin.sqlite.count_bili_today("comment") >= max_comments):
                        entry["comment_skipped"] = "daily limit"
                    else:
                        ctx_comments = await self.comments(int(aid), 8)
                        system = self.plugin.persona.system_prompt("group", "bili", "")
                        messages = self.plugin.persona.bili_comment_prompt(
                            item.get("title", ""), item.get("description", ""), item.get("up", "")
                        )
                        if ctx_comments:
                            lines = "\n".join(f"- {c['name']}: {c['content'][:80]}" for c in ctx_comments)
                            messages.append({"role": "user", "content": f"热门评论：\n{lines}"})
                        text = await self.plugin.llm.complete(provider, system, messages, temperature=0.95, max_tokens=120)
                        text = text.strip().strip('"“”').splitlines()[0] if text.strip() else ""
                        if text:
                            await self.reply(int(aid), text)
                            entry["commented"] = True
                            entry["comment"] = text
                            self.plugin.sqlite.log_bili("comment", item.get("bvid", ""), text)
            except Exception as exc:  # noqa: BLE001
                entry["error"] = str(exc)
                self.last_error = str(exc)
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: bili action failed: %s", exc)
            results.append(entry)
        self.plugin.sqlite.log_bili("run", "", f"{len(results)} videos")
        self.last_run = {"at": time.time(), "results": results}
        if cfg.get("bili.notify_owner", True) and results:
            lines = []
            for entry in results:
                video = entry["video"]
                tags = []
                if entry.get("liked"):
                    tags.append("点赞")
                if entry.get("commented"):
                    tags.append("评论")
                suffix = f"（{'、'.join(tags)}）" if tags else ""
                lines.append(f"· {video.get('title', '')[:40]}{suffix}")
            await self.plugin.bot.notify_owner("刷了会儿B站：\n" + "\n".join(lines))
        return {"ok": True, "count": len(results), "results": results}

    async def status(self) -> Dict[str, Any]:
        cfg = self.plugin.cfg
        info: Dict[str, Any] = {}
        if str(cfg.get("bili.sessdata", "") or "").strip():
            try:
                info = await self.nav()
            except Exception as exc:  # noqa: BLE001
                info = {"error": str(exc)}
        next_ts = self._next_ts()
        return {
            "enabled": bool(cfg.get("bili.auto_browse", False)),
            "account": info,
            "runs_today": self.plugin.sqlite.count_bili_today("run"),
            "comments_today": self.plugin.sqlite.count_bili_today("comment"),
            "next_at": next_ts,
            "next_text": fmt_ts(next_ts),
            "last_run": self.last_run,
            "recent": self.plugin.sqlite.recent_bili(12),
            "last_error": self.last_error,
        }
