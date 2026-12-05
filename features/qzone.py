"""QQ空间 (Qzone): read feeds and publish text 说说, with a daily quota."""
from __future__ import annotations

import asyncio
import random
import time
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

import aiohttp

from ..core.util import clean_zone_text, gtk, unwrap_jsonp

BASE = "https://user.qzone.qq.com"
LIST_URL = BASE + "/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6"
COMMENT_URL = BASE + "/proxy/domain/taotao.qzone.qq.com/cgi-bin/emotion_cgi_re_feeds"
PUBLISH_URL = BASE + "/proxy/domain/taotao.qzone.qq.com/cgi-bin/emotion_cgi_publish_v6"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class QzoneService:
    def __init__(self, plugin):
        self.plugin = plugin
        self._session: Optional[aiohttp.ClientSession] = None
        self._cache: Optional[Dict[str, str]] = None
        self._cache_at = 0.0
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self.last_error = ""

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="neko_qq_qzone")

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

    # -- cookies -----------------------------------------------------------
    async def context(self, force: bool = False) -> Dict[str, str]:
        if not force and self._cache and time.time() - self._cache_at < 600:
            return self._cache
        cfg = self.plugin.cfg
        jar: Dict[str, str] = {}
        if cfg.get("qzone.use_onebot_cookies", True) and self.plugin.onebot.connected:
            raw = await self.plugin.onebot.get_cookies("user.qzone.qq.com")
            for part in str(raw or "").split(";"):
                if "=" in part:
                    key, value = part.split("=", 1)
                    jar[key.strip()] = value.strip()
        if not jar:
            uin = str(cfg.get("qzone.uin", "") or "").strip().lstrip("o")
            if uin:
                jar["uin"] = "o" + uin
            if cfg.get("qzone.skey"):
                jar["skey"] = str(cfg.get("qzone.skey"))
            if cfg.get("qzone.p_skey"):
                jar["p_skey"] = str(cfg.get("qzone.p_skey"))
        uin = str(jar.get("uin", "")).lstrip("o")
        p_skey = jar.get("p_skey") or jar.get("skey") or ""
        if not uin or not p_skey:
            raise RuntimeError("没有可用的 QQ 空间 cookie：请确认 OneBot 已连接，或在设置里填写 uin / p_skey")
        cookie = "; ".join(f"{k}={v}" for k, v in jar.items() if v)
        self._cache = {"uin": uin, "p_skey": p_skey, "skey": jar.get("skey", ""), "gtk": gtk(p_skey), "cookie": cookie}
        self._cache_at = time.time()
        return self._cache

    async def cookie_ok(self) -> Dict[str, Any]:
        try:
            ctx = await self.context(force=True)
            return {"ok": True, "uin": ctx["uin"], "source": "onebot" if self.plugin.cfg.get("qzone.use_onebot_cookies", True) else "manual"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    # -- transport ---------------------------------------------------------
    async def _request(
        self,
        url: str,
        *,
        method: str = "GET",
        params: Optional[Dict[str, Any]] = None,
        form: Optional[Dict[str, Any]] = None,
    ) -> Any:
        ctx = await self.context()
        query = {k: str(v) for k, v in (params or {}).items() if v is not None}
        headers = {
            "cookie": ctx["cookie"],
            "referer": f"{BASE}/{ctx['uin']}",
            "origin": BASE,
            "user-agent": UA,
            "accept": "*/*",
            "accept-language": "zh-CN,zh;q=0.9",
        }
        body = None
        if form:
            headers["content-type"] = "application/x-www-form-urlencoded"
            body = aiohttp.FormData(form)
        session = await self._http()
        try:
            async with session.request(
                method,
                url,
                params=query,
                data=body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=25),
            ) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise RuntimeError(f"QQ空间接口 HTTP {resp.status}")
        except aiohttp.ClientError as exc:
            raise RuntimeError(f"QQ空间网络错误: {exc}") from exc
        try:
            return unwrap_jsonp(text)
        except Exception as exc:  # noqa: BLE001
            self._cache = None
            raise RuntimeError("QQ空间返回了非 JSON 内容（cookie 可能已失效，请重新登录 QQ）") from exc

    # -- read --------------------------------------------------------------
    async def feeds(self, uin: Optional[str] = None, limit: int = 10) -> Dict[str, Any]:
        ctx = await self.context()
        target = str(uin or ctx["uin"])
        data = await self._request(
            LIST_URL,
            params={
                "uin": target,
                "ftype": 0,
                "sort": 0,
                "pos": 0,
                "num": max(1, min(40, int(limit))),
                "replynum": 5,
                "g_tk": ctx["gtk"],
                "callback": "_preloadCallback",
                "code_version": 1,
                "format": "jsonp",
                "need_private_comment": 1,
            },
        )
        code = data.get("code") if isinstance(data, dict) else None
        if code not in (0, None):
            raise RuntimeError(f"QQ空间读取失败（code={code}）")
        items = []
        for raw in (data.get("msglist") or [])[: int(limit)]:
            if not isinstance(raw, dict):
                continue
            images = []
            for pic in raw.get("pic") or []:
                if isinstance(pic, dict):
                    url = pic.get("url2") or pic.get("url1") or pic.get("url3") or pic.get("url") or ""
                    if url:
                        images.append(str(url).replace("http://", "https://", 1))
            items.append(
                {
                    "tid": str(raw.get("tid") or ""),
                    "content": clean_zone_text(raw.get("content")),
                    "created": raw.get("created_time"),
                    "images": images,
                    "comments": int(raw.get("commentnum") or 0),
                    "likes": int(raw.get("likenum") or 0),
                }
            )
        return {"uin": target, "nickname": ((data.get("logininfo") or {}) or {}).get("name", ""), "feeds": items}

    # -- write -------------------------------------------------------------
    async def publish(self, content: str) -> Dict[str, Any]:
        cfg = self.plugin.cfg
        text = clean_zone_text(content)
        if not text:
            raise RuntimeError("说说内容为空")
        max_chars = int(cfg.get("qzone.max_chars", 300) or 300)
        if max_chars > 0 and len(text) > max_chars:
            text = text[:max_chars]
        ctx = await self.context()
        data = await self._request(
            PUBLISH_URL,
            method="POST",
            params={"g_tk": ctx["gtk"]},
            form={
                "syn_tweet_verson": 1,
                "paramstr": 1,
                "who": 1,
                "con": text,
                "feedversion": 1,
                "ver": 1,
                "uin": ctx["uin"],
                "hostuin": ctx["uin"],
                "code_version": 1,
                "format": "jsonp",
                "qzreferrer": f"{BASE}/{ctx['uin']}",
            },
        )
        code = int((data or {}).get("code", -1) if isinstance(data, dict) else -1)
        if code not in (0,):
            message = (data or {}).get("message") or (data or {}).get("msg") or ""
            raise RuntimeError(f"发布失败（code={code} {message}）")
        tid = str((data or {}).get("tid") or "")
        self.plugin.sqlite.log_qzone(text, tid)
        if cfg.get("qzone.notify_owner", True):
            await self.plugin.bot.notify_owner(f"发了一条QQ空间说说：\n{text}")
        return {"ok": True, "tid": tid, "content": text}

    async def comment(self, tid: str, host_uin: str, content: str) -> Dict[str, Any]:
        ctx = await self.context()
        text = (content or "").strip()
        if not text:
            raise RuntimeError("评论内容为空")
        data = await self._request(
            COMMENT_URL,
            method="POST",
            params={"g_tk": ctx["gtk"]},
            form={
                "topicId": f"{host_uin}_{tid}__1",
                "uin": ctx["uin"],
                "hostUin": host_uin,
                "feedsType": 100,
                "inCharset": "utf-8",
                "outCharset": "utf-8",
                "plat": "qzone",
                "source": "ic",
                "platformid": 52,
                "format": "fs",
                "ref": "feeds",
                "content": text,
            },
        )
        code = int((data or {}).get("code", -1) if isinstance(data, dict) else -1)
        return {"ok": code == 0, "code": code, "message": (data or {}).get("message", "")}

    # -- automatic posting -------------------------------------------------
    def _next_ts(self) -> float:
        raw = self.plugin.sqlite.get_kv("qzone_next_ts", 0)
        try:
            return float(raw or 0)
        except (TypeError, ValueError):
            return 0.0

    def _schedule_next(self) -> None:
        cfg = self.plugin.cfg
        now = datetime.now()
        start_h = int(cfg.get("qzone.post_start", 9) or 0) % 24
        end_h = int(cfg.get("qzone.post_end", 23) or 0) % 24
        min_gap = max(10, int(cfg.get("qzone.min_gap_min", 120) or 0)) * 60
        daily = int(cfg.get("qzone.daily_posts", 1) or 0)
        if end_h <= start_h:
            end_h = (start_h + 1) % 24
        start = now.replace(hour=start_h, minute=0, second=0, microsecond=0)
        end = now.replace(hour=end_h, minute=0, second=0, microsecond=0)
        if end <= start:
            end += timedelta(days=1)
        if daily < 0:
            target = now + timedelta(days=3650)
        else:
            if now >= end:
                start += timedelta(days=1)
                end += timedelta(days=1)
            span = max(60, int((end - start).total_seconds()))
            # Spread posts across the window with at least min_gap between them.
            slots = max(1, min(12, int(span / max(min_gap, 600))))
            if str(daily) not in ("0", ""):
                slots = max(1, min(slots, daily))
            index = random.randrange(slots)
            offset = int(span * (index + random.random()) / slots)
            target = start + timedelta(seconds=offset)
            if target < now:
                target = now + timedelta(seconds=min_gap)
            if target > end:
                target = end
        self.plugin.sqlite.set_kv("qzone_next_ts", target.timestamp())

    async def _loop(self) -> None:
        await asyncio.sleep(30)
        while not self._stop.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                if self.plugin.logger:
                    self.plugin.logger.warning("neko_qq: qzone tick failed: %s", exc)
            await asyncio.sleep(300)

    async def tick(self) -> None:
        cfg = self.plugin.cfg
        if not cfg.get("qzone.enabled", False) or cfg.get("dry_run", False):
            return
        daily = int(cfg.get("qzone.daily_posts", 1) or 0)
        if daily < 0:
            return
        if daily > 0 and self.plugin.sqlite.count_qzone_today() >= daily:
            return
        last = self.plugin.sqlite.last_qzone()
        min_gap = max(10, int(cfg.get("qzone.min_gap_min", 120) or 0)) * 60
        if last and time.time() - float(last.get("ts") or 0) < min_gap:
            return
        if time.time() < self._next_ts():
            return
        await self.auto_post()

    async def generate(self) -> Dict[str, Any]:
        """Ask the model for a post, without publishing it."""
        cfg = self.plugin.cfg
        provider = self.plugin.llm.global_provider()
        if not provider:
            raise RuntimeError("没有可用的模型，无法生成说说")
        system = self.plugin.persona.system_prompt("group", "qzone", "")
        messages = self.plugin.persona.qzone_prompt(
            int(cfg.get("qzone.min_chars", 20) or 20),
            int(cfg.get("qzone.max_chars", 300) or 300),
        )
        content = await self.plugin.llm.complete(provider, system, messages, temperature=1.0)
        content = content.strip().strip('"“”')
        if not content:
            raise RuntimeError("模型没有生成内容")
        max_chars = int(cfg.get("qzone.max_chars", 300) or 300)
        if max_chars > 0 and len(content) > max_chars:
            content = content[:max_chars]
        return {"ok": True, "content": content, "generated": True}

    async def auto_post(self) -> Dict[str, Any]:
        generated = await self.generate()
        result = await self.publish(generated["content"])
        self._schedule_next()
        result["generated"] = True
        return result

    # -- status ------------------------------------------------------------
    async def status(self) -> Dict[str, Any]:
        cfg = self.plugin.cfg
        next_ts = self._next_ts()
        return {
            "enabled": bool(cfg.get("qzone.enabled", False)),
            "daily_posts": cfg.get("qzone.daily_posts", 1),
            "posted_today": self.plugin.sqlite.count_qzone_today(),
            "last": self.plugin.sqlite.last_qzone(),
            "next_at": next_ts,
            "next_text": datetime.fromtimestamp(next_ts).strftime("%m-%d %H:%M") if next_ts else "",
            "cookie": await self.cookie_ok(),
            "recent": self.plugin.sqlite.recent_qzone(10),
            "last_error": self.last_error,
        }
