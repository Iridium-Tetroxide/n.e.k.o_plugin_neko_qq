"""N.E.K.O. QQ assistant plugin.

One plugin that connects N.E.K.O. to QQ through OneBot 11 (NapCat / LLOneBot):
chat replies with per-session models, short/long-term memory, mood and
favorability, proactive interjections, QQ空间, Bilibili and QQ Mail.

Settings live in ``data/config.json`` and are edited from ``static/index.html``,
which calls the entries below through the host ``/runs`` bridge.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from plugin.sdk.plugin import (
    Err,
    NekoPluginBase,
    Ok,
    SdkError,
    lifecycle,
    neko_plugin,
    plugin_entry,
)

from .core.config import DEFAULTS, ConfigStore
from .core.llm import LLMError, LLMHub
from .core.store import Store
from .features.affect import FavorService, MoodService, extract_favor_delta
from .features.dependency import DependencyService, extract_dependency
from .features.bili import BiliService
from .features.behavior import BehaviorService
from .features.sleep import SleepGuard
from .features.imagegen import ImageError, ImageService
from .core.trust import TrustService
from .features.mail import MailService
from .features.qzone import QzoneService
from .features.replyquota import ReplyQuotaService
from .features.report import ReportService
from .features.snowluma import SnowLumaService
from .qq.bot import QQBot
from .qq.memory import MemoryService
from .qq.onebot import OneBotClient
from .qq.persona import PersonaService


@neko_plugin
class NekoQQPlugin(NekoPluginBase):
    def __init__(self, ctx):
        super().__init__(ctx)
        try:
            self.logger = self.enable_file_logging(log_level="INFO")
        except Exception:  # noqa: BLE001 - logging must never block the plugin
            self.logger = getattr(self, "logger", None)

        self.data_dir = self._resolve_data_dir()
        self.cfg = ConfigStore(self.data_dir / "config.json", self.logger)
        self.sqlite = Store(self.data_dir / "neko.db")
        self.llm = LLMHub(self)
        self.persona = PersonaService(self)
        self.memory = MemoryService(self)
        self.mood = MoodService(self)
        self.favor = FavorService(self)
        self.trust = TrustService(self)
        self.dependency = DependencyService(self)
        self.behavior = BehaviorService(self)
        self.sleep = SleepGuard(self)
        self.image = ImageService(self)
        self.reply_quota = ReplyQuotaService(self)
        self.onebot = OneBotClient(self)
        self.bot = QQBot(self)
        self.qzone = QzoneService(self)
        self.bili = BiliService(self)
        self.mail = MailService(self)
        self.report = ReportService(self)
        self.snowluma = SnowLumaService(self)
        self.onebot.on_event = self.bot.on_event
        self.onebot.on_ready = self._on_onebot_ready
        self._started = False
        self._started_at = 0.0
        self._background_started = False
        self._snowluma_task: Optional[asyncio.Task] = None
        self._supervisor_task: Optional[asyncio.Task] = None
        self._compress_task: Optional[asyncio.Task] = None

    # -- paths -------------------------------------------------------------
    def _resolve_data_dir(self) -> Path:
        candidates: List[Any] = []
        try:
            candidates.append(self.data_path("config.json"))
        except Exception:  # noqa: BLE001
            pass
        try:
            candidates.append(self.data_path())
        except Exception:  # noqa: BLE001
            pass
        try:
            candidates.append(Path(self.storage_dir) / "data" / "config.json")
        except Exception:  # noqa: BLE001
            pass
        for candidate in candidates:
            if not candidate:
                continue
            path = Path(str(candidate))
            if path.suffix:
                path = path.parent
            try:
                path.mkdir(parents=True, exist_ok=True)
                return path
            except OSError:
                continue
        fallback = Path.cwd() / "neko_qq_data"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback

    # -- lifecycle ---------------------------------------------------------
    @lifecycle(id="startup")
    async def startup(self, **_):
        try:
            await self.cfg.load()
            self.sqlite.init()
            # 不要在 startup 里起后台任务：宿主用 asyncio.run 跑这个钩子，
            # 钩子返回后 loop 关闭，create_task 出来的连接/循环会被全部取消。
            # 真正的启动在 _on_command_loop_start（宿主常驻 loop）里做。
            self._background_started = False
            self._started = True
            self._started_at = __import__("time").time()
            if self.logger:
                self.logger.info(
                    "neko_qq: started (qq={}, onebot={}, models={})",
                    self.cfg.get("bot.qq", ""),
                    self.cfg.get("bot.onebot_ws", ""),
                    len(self.llm.providers()),
                )
            return Ok(
                {
                    "status": "running",
                    "data_dir": str(self.data_dir),
                    "models": len(self.llm.providers()),
                    "qq": self.cfg.get("bot.qq", ""),
                }
            )
        except Exception as exc:  # noqa: BLE001
            if self.logger:
                self.logger.exception("neko_qq: startup failed: %s", exc)
            return Err(SdkError(f"启动失败: {exc}"))

    @lifecycle(id="shutdown")
    async def shutdown(self, **_):
        for task in (self._supervisor_task, self._snowluma_task, self._compress_task):
            if task and not task.done():
                task.cancel()
        await self._stop_services()
        try:
            self.report.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            await self.image.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            await self.llm.close()
        except Exception:  # noqa: BLE001
            pass
        if self.logger:
            self.logger.info("neko_qq: shutdown")
        return Ok({"status": "shutdown"})

    async def _apply_services(self) -> None:
        # SnowLuma 可能重新生成 OneBot token；启动时对一次，避免 401。
        try:
            await self._sync_snowluma_endpoint()
        except Exception as exc:  # noqa: BLE001
            if self.logger:
                self.logger.warning("neko_qq: snowluma endpoint sync failed: %s", exc)
        url = str(self.cfg.get("bot.onebot_ws", "") or "").strip()
        if url and (not self.onebot._task or self.onebot._task.done()):
            self.onebot.start()
        if not url and self.onebot._task:
            await self.onebot.stop()
        if not self.bot._proactive_task or self.bot._proactive_task.done():
            self.bot.start()
        if not self.qzone._task or self.qzone._task.done():
            self.qzone.start()
        if not self.bili._task or self.bili._task.done():
            self.bili.start()
        if not self.mail._task or self.mail._task.done():
            self.mail.start()
        if self.cfg.get("snowluma.enabled", True) and self.cfg.get("snowluma.auto_start", False):
            if not self._snowluma_task or self._snowluma_task.done():
                self._snowluma_task = asyncio.create_task(self._auto_snowluma())
        if self.cfg.get("memory_compress.enabled", True):
            if not self._compress_task or self._compress_task.done():
                self._compress_task = asyncio.create_task(self._compress_loop())

    async def _compress_loop(self) -> None:
        """Background memory compaction; runs on the long-lived command loop."""
        try:
            await asyncio.sleep(60)
            while True:
                if not self.cfg.get("memory_compress.enabled", True):
                    await asyncio.sleep(1800)
                    continue
                try:
                    result = await self.memory.compress_all("all")
                    if result.get("merged_scopes") and self.logger:
                        self.logger.info(
                            "neko_qq: memory auto-compress merged %s scopes, saved %s notes",
                            result.get("merged_scopes"),
                            result.get("saved_notes"),
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    if self.logger:
                        self.logger.warning("neko_qq: memory auto-compress failed: %s", exc)
                hours = max(1, min(168, int(self.cfg.get("memory_compress.interval_hours", 12) or 12)))
                await asyncio.sleep(hours * 3600)
        except asyncio.CancelledError:
            raise

    async def _on_command_loop_start(self) -> None:
        """Host invokes this on its long-lived command loop (not the transient startup loop).

        ``@lifecycle(startup)`` runs under ``asyncio.run``; every task created there is
        cancelled when the hook returns.  All persistent loops must therefore be spawned here.
        """
        self._background_started = True
        try:
            await self._apply_services()
            if self.logger:
                self.logger.info("neko_qq: background services started on command loop")
        except Exception as exc:  # noqa: BLE001
            if self.logger:
                self.logger.warning("neko_qq: background start failed: %s", exc)

    async def _stop_services(self) -> None:
        self._background_started = False
        await self.onebot.stop()
        await self.bot.stop()
        await self.qzone.stop()
        await self.bili.stop()
        await self.mail.stop()

    async def _on_onebot_ready(self, info: Dict[str, Any]) -> None:
        if self.logger:
            self.logger.info("neko_qq: onebot connected as {} ({})", info.get("nickname"), info.get("self_id"))
        if self.cfg.get("bot.notify_online", False):
            await self.bot.notify_owner(f"QQ 助手已上线：{info.get('nickname')} ({info.get('self_id')})")

    # -- state -------------------------------------------------------------
    def _favors_with_trust(self) -> List[Dict[str, Any]]:
        rows = self.favor.list(80)
        for row in rows:
            try:
                qq = row.get("qq")
                if self.trust.is_owner(qq):
                    summary = {"score": 1.0, "band": "high", "band_label": "高信任",
                               "source": "owner", "owner": True, "manual": 0.0}
                else:
                    summary = self.trust.cached(qq)
                    if not summary.get("known") and self.trust.is_registered(qq):
                        summary = self.trust.registry_default(qq)
                if not summary.get("known") and not summary.get("owner") and abs(float(row.get("value") or 0)) > 0:
                    summary = dict(summary)
                    summary.update({"known": True, "source": "default",
                                    "score": summary.get("score") or 0.5,
                                    "band": summary.get("band") or "medium",
                                    "band_label": summary.get("band_label") or "中信任"})
                known = bool(summary.get("known") or summary.get("owner"))
                row["trust"] = summary.get("score") if known else None
                row["trust_band"] = summary.get("band_label") if known else None
                row["trust_source"] = summary.get("source") if known else "unrecorded"
                row["trust_manual"] = summary.get("manual") or 0
                row["trust_owner"] = bool(summary.get("owner"))
                row["favor_cap"] = self.favor.cap_for(row.get("qq"))
                info = self.favor.composite(qq, summary)
                row["composite"] = info["score"] if known else None
                row["composite_band"] = info["band"] if known else ""
                row["composite_guidance"] = self.favor.composite_guidance(info["band"]) if known else ""
            except Exception:  # noqa: BLE001
                row["trust"] = None
                row["trust_band"] = ""
                row["trust_source"] = "error"
        # Zero rows with no trust record are leftovers from read-only lookups;
        # do not show them until the account actually interacts with the bot.
        return [
            row for row in rows
            if not (abs(float(row.get("value") or 0)) < 1e-9 and row.get("trust") is None)
        ]

    async def _state(self) -> Dict[str, Any]:
        if not self._background_started:
            # Older hosts may not call _on_command_loop_start; an entry handler also
            # runs on the long-lived loop, so this is a safe place to revive services.
            self._background_started = True
            try:
                await self._apply_services()
            except Exception as exc:  # noqa: BLE001
                if self.logger:
                    self.logger.warning("neko_qq: lazy background start failed: %s", exc)
        cfg = self.cfg.redacted()
        return {
            "config": cfg,
            "defaults": DEFAULTS,
            "onebot": self.onebot.status(),
            "bot": self.bot.status(),
            "models": {
                "providers": [
                    {
                        "id": p.get("id"),
                        "name": p.get("name"),
                        "type": p.get("type"),
                        "model": p.get("model"),
                        "base_url": p.get("base_url"),
                        "configured": bool(p.get("api_key")) or p.get("type") == "host",
                    }
                    for p in self.llm.providers()
                ],
                "routing": self.llm.routing_table(),
            },
            "mood": {"value": self.mood.get(), "label": self.mood.label(), "chatty": self.mood.chatty()},
            "favors": self._favors_with_trust(),
            "dependencies": self.dependency.list(80),
            "trust": {
                "enabled": self.trust.enabled(),
                "weight": self.trust.weight(),
                "cached": self.trust.cached_all(),
                "manual": self.trust.manual_rows(),
                "accounts": self.trust.accounts(),
            },
            "rules": self.behavior.rules(),
            "blacklist": {
                "threshold": self.behavior.blacklist_threshold(),
                "accounts": self.behavior.list_accounts(),
            },
            "memory": self.memory.stats(),
            "memory_compress": self.memory.compress_status(),
            "qzone": {
                "enabled": bool(self.cfg.get("qzone.enabled", False)),
                "posted_today": self.sqlite.count_qzone_today(),
                "next_at": self.qzone._next_ts(),
                "recent": self.sqlite.recent_qzone(6),
            },
            "bili": {
                "enabled": bool(self.cfg.get("bili.auto_browse", False)),
                "runs_today": self.sqlite.count_bili_today("run"),
                "comments_today": self.sqlite.count_bili_today("comment"),
                "recent": self.sqlite.recent_bili(6),
            },
            "mail": {
                "enabled": bool(self.cfg.get("mail.enabled", False)),
                "configured": self.mail.configured(),
                "limits": self.mail.limit_allowed(),
                "last_check": self.mail.last_check,
                "recent": self.sqlite.recent_mail(6),
            },
            "report": self.report.status(),
            "reply_quota": self.reply_quota.status(),
            "snowluma": await self.snowluma.status(),
            "data_dir": str(self.data_dir),
            "started": self._started,
        }

    @plugin_entry(
        id="ui_state",
        name="读取设置状态",
        description="返回插件全部设置、运行状态、好感度、心情与最近记录，供设置页加载。",
        timeout=30.0,
    )
    async def ui_state(self, **_):
        try:
            return Ok(await self._state())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取状态失败: {exc}"))

    # -- config ------------------------------------------------------------
    @plugin_entry(
        id="save_config",
        name="保存设置",
        description="用设置页提交的完整配置替换当前配置（掩码密钥会保留原值）。",
        input_schema={
            "type": "object",
            "properties": {"config": {"type": "object", "description": "完整配置对象"}},
            "required": ["config"],
        },
        timeout=60.0,
        metadata={"agent_hidden": True},
    )
    async def save_config(self, config: Dict[str, Any], **_):
        try:
            old_url = str(self.cfg.get("bot.onebot_ws", "") or "")
            old_token = str(self.cfg.get("bot.token", "") or "")
            await self.cfg.replace(config)
            rules = config.get("persona", {}).get("rules", []) if isinstance(config, dict) else []
            has_emotional_rule = any(
                isinstance(rule, dict) and str(rule.get("id") or "") == "no_emotional_dependence"
                for rule in (rules or [])
            )
            self.cfg.set("behavior.emotional_rule_removed", not has_emotional_rule)
            self.qzone._cache = None
            new_url = str(self.cfg.get("bot.onebot_ws", "") or "")
            new_token = str(self.cfg.get("bot.token", "") or "")
            if (old_url, old_token) != (new_url, new_token):
                await self.onebot.restart() if new_url else await self.onebot.stop()
            if not self.cfg.get("enabled", True):
                await self.onebot.stop()
            elif new_url and not self.onebot._task:
                self.onebot.start()
            return Ok({"ok": True, "config": self.cfg.redacted()})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"保存失败: {exc}"))

    @plugin_entry(
        id="reset_config",
        name="恢复默认设置",
        description="把所有设置恢复为内置默认值。",
        timeout=60.0,
        metadata={"agent_hidden": True},
    )
    async def reset_config(self, **_):
        try:
            await self.cfg.reset()
            self.qzone._cache = None
            return Ok({"ok": True, "config": self.cfg.redacted()})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"恢复默认失败: {exc}"))

    # -- model helpers -----------------------------------------------------
    @plugin_entry(
        id="test_model",
        name="测试模型",
        description="向指定模型发送一条短消息，确认密钥和地址可用。",
        input_schema={
            "type": "object",
            "properties": {"provider_id": {"type": "string", "description": "模型配置 id，留空测试全局模型"}},
        },
        timeout=120.0,
        metadata={"agent_hidden": True},
    )
    async def test_model(self, provider_id: str = "", **_):
        try:
            return Ok(await self.llm.test(provider_id))
        except (LLMError, Exception) as exc:  # noqa: BLE001
            return Err(SdkError(f"测试失败: {exc}"))

    @plugin_entry(
        id="import_host_models",
        name="导入N.E.K.O.模型",
        description="把 N.E.K.O. 主程序里配置的模型槽位导入为插件模型（含真实密钥，仅存本机）。",
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def import_host_models(self, **_):
        try:
            path = self._host_models_path()
            if not path or not path.exists():
                return Err(SdkError("没找到 N.E.K.O. 的 plugin_models.json"))
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            slots = raw.get("slots") or {}
            providers = self.llm.providers()
            known = {(p.get("base_url"), p.get("model")) for p in providers}
            added = 0
            for slot_id, slot in slots.items():
                if not isinstance(slot, dict):
                    continue
                base_url = str(slot.get("base_url") or "").strip()
                model = str(slot.get("model") or "").strip()
                if not base_url or not model or (base_url, model) in known:
                    continue
                protocol = str(slot.get("protocol") or "openai_chat")
                self.cfg.data.setdefault("models", {}).setdefault("providers", []).append(
                    {
                        "id": f"host_{str(slot_id).replace('slot_', '')[:10]}",
                        "name": str(slot.get("name") or model),
                        "type": "anthropic" if protocol == "anthropic_messages" else "openai",
                        "base_url": base_url,
                        "api_key": str(slot.get("api_key") or ""),
                        "model": model,
                        "temperature": 0.8,
                        "max_tokens": 800,
                        "timeout": 120,
                    }
                )
                added += 1
            if added:
                await self.cfg.save()
            return Ok({"ok": True, "added": added, "total": len(self.llm.providers())})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"导入失败: {exc}"))

    @staticmethod
    def _host_models_path() -> Optional[Path]:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        path = Path(base) / "N.E.K.O" / "config" / "plugin_models.json"
        return path if path.exists() else None

    # -- connection --------------------------------------------------------
    @plugin_entry(
        id="restart_onebot",
        name="重连QQ",
        description="重新连接 OneBot WebSocket。",
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def restart_onebot(self, **_):
        try:
            await self._sync_snowluma_endpoint()
            await self.onebot.restart()
            return Ok({"ok": True})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"重连失败: {exc}"))

    # -- snowluma ----------------------------------------------------------
    async def _sync_snowluma_endpoint(self) -> Dict[str, Any]:
        """Keep bot.onebot_ws / bot.token in sync with SnowLuma's own config."""
        if not (self.cfg.get("snowluma.enabled", True) and self.cfg.get("snowluma.auto_connect", True)):
            return {"synced": False, "reason": "未启用自动填入"}
        endpoint = self.snowluma.read_endpoint()
        if not endpoint.get("found"):
            return {"synced": False, "reason": endpoint.get("reason", "没读到 OneBot 地址")}
        url = str(self.cfg.get("bot.onebot_ws", "") or "").strip()
        token = str(self.cfg.get("bot.token", "") or "").strip()
        want_url = endpoint["ws_url"]
        want_token = endpoint.get("token") or ""
        if url == want_url and token == want_token:
            return {"synced": False, "reason": "已是最新", "ws_url": want_url}
        await self.cfg.update({"bot": {"onebot_ws": want_url, "token": want_token}})
        return {"synced": True, "ws_url": want_url, "token_set": bool(want_token)}

    async def _apply_snowluma_endpoint(self) -> Dict[str, Any]:
        """Read SnowLuma's own OneBot config and point our client at it."""
        endpoint = self.snowluma.read_endpoint()
        if not endpoint.get("found"):
            return {"applied": False, "reason": endpoint.get("reason", "没读到 OneBot 地址")}
        if not self.cfg.get("snowluma.auto_connect", True):
            return {"applied": False, "reason": "已关闭自动填入", "ws_url": endpoint["ws_url"]}
        await self.cfg.update(
            {"bot": {"onebot_ws": endpoint["ws_url"], "token": endpoint.get("token", "")}}
        )
        if self.onebot._task:
            await self.onebot.stop()
        self.onebot.start()
        return {
            "applied": True,
            "ws_url": endpoint["ws_url"],
            "token_set": bool(endpoint.get("token")),
        }

    async def _auto_snowluma(self) -> None:
        try:
            info = self.snowluma.detect()
            if not info.get("installed"):
                return
            result = await self.snowluma.start()
            if result.get("ok"):
                await self._apply_snowluma_endpoint()
            elif self.logger:
                self.logger.warning("neko_qq: snowluma auto start failed: %s", result.get("message"))
        except Exception as exc:  # noqa: BLE001
            if self.logger:
                self.logger.warning("neko_qq: snowluma auto start error: %s", exc)

    @plugin_entry(
        id="snowluma_status",
        name="SnowLuma状态",
        description="查看 SnowLuma 是否已安装、是否在运行，以及它配置的 OneBot 地址。",
        timeout=30.0,
    )
    async def snowluma_status(self, **_):
        try:
            return Ok(await self.snowluma.status())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取 SnowLuma 状态失败: {exc}"))

    @plugin_entry(
        id="snowluma_deploy",
        name="一键部署SnowLuma",
        description="用已解压的 SnowLuma 目录完成配置：首次生成控制台密码、后台启动、读取 OneBot 地址并填入连接设置。不会下载或解压 SnowLuma。",
        input_schema={
            "type": "object",
            "properties": {
                "directory": {"type": "string", "description": "SnowLuma 解压后的根目录（含 index.mjs）；留空则用已保存的目录"},
            },
        },
        timeout=120.0,
        metadata={"agent_hidden": True},
    )
    async def snowluma_deploy(self, directory: str = "", **_):
        try:
            result = await self.snowluma.deploy(directory.strip() or None)
            if result.get("ok"):
                result["connect"] = await self._apply_snowluma_endpoint()
            result["status"] = await self.snowluma.status()
            return Ok(result)
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"部署 SnowLuma 失败: {exc}"))

    @plugin_entry(
        id="snowluma_start",
        name="启动SnowLuma",
        description="在后台启动已安装的 SnowLuma，并把 OneBot 地址填入连接设置。",
        timeout=120.0,
        metadata={"agent_hidden": True},
    )
    async def snowluma_start(self, **_):
        try:
            result = await self.snowluma.start()
            if result.get("ok"):
                result["connect"] = await self._apply_snowluma_endpoint()
            return Ok(result)
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"启动 SnowLuma 失败: {exc}"))

    @plugin_entry(
        id="snowluma_stop",
        name="停止SnowLuma",
        description="停止由本插件启动的 SnowLuma。",
        timeout=60.0,
        metadata={"agent_hidden": True},
    )
    async def snowluma_stop(self, **_):
        try:
            return Ok(await self.snowluma.stop())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"停止 SnowLuma 失败: {exc}"))

    @plugin_entry(
        id="snowluma_apply",
        name="填入SnowLuma连接",
        description="重新读取 SnowLuma 的 OneBot 配置，填入 WebSocket 地址和 token 并重连。",
        timeout=60.0,
        metadata={"agent_hidden": True},
    )
    async def snowluma_apply(self, **_):
        try:
            return Ok(await self._apply_snowluma_endpoint())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"填入连接失败: {exc}"))

    @plugin_entry(
        id="snowluma_password",
        name="显示SnowLuma密码",
        description="显示本插件为 SnowLuma 生成的控制台密码（只在本机面板可见）。",
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def snowluma_password(self, **_):
        try:
            status = await self.snowluma.status()
            return Ok({
                "password": self.snowluma.password(),
                "webui_url": self.snowluma.webui_url(),
                "webui_configured": bool(status.get("webui_configured")),
            })
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取密码失败: {exc}"))

    @plugin_entry(
        id="snowluma_reset_password",
        name="重置SnowLuma密码",
        description="删除 SnowLuma 的 webui.json 并重启，生成新的控制台密码。只对插件自己启动的实例有效。",
        timeout=150.0,
        metadata={"agent_hidden": True},
    )
    async def snowluma_reset_password(self, **_):
        try:
            return Ok(await self.snowluma.reset_password())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"重置密码失败: {exc}"))

    @plugin_entry(
        id="snowluma_open_ui",
        name="打开SnowLuma面板",
        description="用系统浏览器打开 SnowLuma 的 WebUI。",
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def snowluma_open_ui(self, **_):
        try:
            return Ok(self.snowluma.open_webui())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"打开面板失败: {exc}"))

    @plugin_entry(
        id="snowluma_open_folder",
        name="打开SnowLuma目录",
        description="在资源管理器里打开 SnowLuma 安装目录。",
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def snowluma_open_folder(self, **_):
        try:
            return Ok(self.snowluma.open_folder())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"打开目录失败: {exc}"))

    @plugin_entry(
        id="send_test",
        name="发送测试消息",
        description="往指定的私聊或群聊发一条文本，用于验证连接。",
        input_schema={
            "type": "object",
            "properties": {
                "chat_type": {"type": "string", "enum": ["private", "group"]},
                "chat_id": {"type": "string", "description": "QQ号或群号"},
                "text": {"type": "string", "description": "消息内容"},
            },
            "required": ["chat_type", "chat_id", "text"],
        },
        timeout=60.0,
        metadata={"agent_hidden": True},
    )
    async def send_test(self, chat_type: str, chat_id: str, text: str, **_):
        try:
            chat_type = "group" if chat_type == "group" else "private"
            if not self.onebot.status().get("connected"):
                return Err(SdkError("OneBot 没有连接：请先启动 NapCat / OneBot 并确认地址和 token"))
            ok = await self.bot.send_text(chat_type, str(chat_id), str(text))
            if not ok:
                return Err(SdkError("发送失败：OneBot 拒绝了这条消息，请检查账号和会话号"))
            return Ok({"ok": True})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"发送失败: {exc}"))

    @plugin_entry(
        id="debug_simulate",
        name="模拟一条QQ消息",
        description="不上QQ，直接跑一遍“收到消息→判断是否回复→人设+记忆+模型→要不要静默”的完整流程，用来调试。",
        input_schema={
            "type": "object",
            "properties": {
                "chat_type": {"type": "string", "enum": ["private", "group"]},
                "chat_id": {"type": "string", "description": "群号或对方QQ号"},
                "qq": {"type": "string", "description": "发消息的人QQ号"},
                "name": {"type": "string", "description": "昵称"},
                "text": {"type": "string", "description": "消息内容"},
                "at_me": {"type": "boolean", "description": "是否 @ 了机器人"},
                "reply_id": {"type": "string", "description": "可选：引用消息的 ID，用来测试看图"},
                "images": {"type": "array", "items": {"type": "string"}, "description": "可选：图片 URL 列表，用来模拟带图消息"},
            },
            "required": ["chat_type", "chat_id", "qq", "text"],
        },
        metadata={"agent_hidden": True},
        timeout=180.0,
    )
    async def debug_simulate(
        self,
        chat_type: str,
        chat_id: str,
        qq: str,
        text: str,
        name: str = "",
        at_me: bool = False,
        reply_id: str = "",
        images: Optional[List[str]] = None,
        **_,
    ):
        try:
            result = await self.bot.simulate(
                chat_type,
                str(chat_id),
                str(qq),
                str(name or qq),
                str(text),
                bool(at_me),
                str(reply_id or ""),
                [str(url) for url in (images or []) if url],
            )
            return Ok(result)
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"模拟失败: {exc}"))

    @plugin_entry(
        id="debug_quoted",
        name="读取被引用的消息",
        description="按 message_id 读取一条消息，返回其中的文字和图片地址，用来排查“引用图片看不到”的问题。",
        input_schema={
            "type": "object",
            "properties": {"message_id": {"type": "string", "description": "消息 ID"}},
            "required": ["message_id"],
        },
        metadata={"agent_hidden": True},
        timeout=60.0,
    )
    async def debug_quoted(self, message_id: str, **_):
        try:
            raw = await self.onebot.get_msg(message_id)
            payload = raw.get("data") if isinstance(raw, dict) else None
            message = ""
            if isinstance(payload, dict):
                message = payload.get("message") or payload.get("raw_message") or ""
            parsed = self.bot._extract(message, str(self.onebot.self_id or ""))
            images = list(parsed.get("images") or [])
            previews = []
            for url in images[:2]:
                data_url = await self.onebot.fetch_image_data_url(url)
                previews.append({"url": url, "data_url_len": len(data_url)})
            return Ok({"text": parsed.get("text", ""), "images": previews, "raw": payload if not message else None})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取失败: {exc}"))

    # -- mood & favor ------------------------------------------------------
    @plugin_entry(
        id="mood_set",
        name="设置心情",
        description="直接设置当前心情值（0-100）。",
        input_schema={
            "type": "object",
            "properties": {"value": {"type": "number", "description": "心情值"}},
            "required": ["value"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def mood_set(self, value: float, **_):
        try:
            result = self.mood.set(float(value))
            return Ok({"ok": True, "value": result, "label": self.mood.label()})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"设置失败: {exc}"))

    @plugin_entry(
        id="favor_set",
        name="设置好感度",
        description="直接设置某个 QQ 的好感度。",
        input_schema={
            "type": "object",
            "properties": {
                "qq": {"type": "string"},
                "value": {"type": "number"},
            },
            "required": ["qq", "value"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def favor_set(self, qq: str, value: float, **_):
        try:
            result = self.favor.set(str(qq), float(value))
            return Ok({"ok": True, "qq": str(qq), "value": result, "band": self.favor.band(str(qq))})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"设置失败: {exc}"))

    @plugin_entry(
        id="favor_add",
        name="增减好感度",
        description="给某个 QQ 加/减好感度。",
        input_schema={
            "type": "object",
            "properties": {
                "qq": {"type": "string"},
                "delta": {"type": "number"},
            },
            "required": ["qq", "delta"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def favor_add(self, qq: str, delta: float, **_):
        try:
            result = self.favor.add(str(qq), float(delta))
            return Ok({"ok": True, "qq": str(qq), "value": result, "band": self.favor.band(str(qq))})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"修改失败: {exc}"))

    @plugin_entry(
        id="favor_lock",
        name="锁定好感度",
        description="锁定/解锁某个 QQ 的好感度；锁定后 bot 不会再自动增减。",
        input_schema={
            "type": "object",
            "properties": {
                "qq": {"type": "string"},
                "locked": {"type": "boolean", "default": True},
            },
            "required": ["qq"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def favor_lock(self, qq: str, locked: bool = True, **_):
        try:
            state = self.favor.set_locked(str(qq), bool(locked))
            return Ok({"ok": True, "qq": str(qq), "locked": state})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"锁定失败: {exc}"))

    @plugin_entry(
        id="trust_refresh",
        name="刷新主线信任度",
        description="从 N.E.K.O 主线读取信任档案；qq 留空时刷新好感列表前 50 人。",
        input_schema={
            "type": "object",
            "properties": {"qq": {"type": "string"}},
        },
        timeout=60.0,
        metadata={"agent_hidden": True},
    )
    async def trust_refresh(self, qq: str = "", **_):
        try:
            if str(qq or "").strip():
                account = str(qq).strip()
                await self.trust.activate(account)
                row = await self.trust.fetch(account)
                return Ok({"ok": True, "profiles": [row]})
            rows = await self.trust.snapshot()
            return Ok({"ok": True, "profiles": rows})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"刷新信任度失败: {exc}"))

    @plugin_entry(
        id="trust_profile",
        name="查看主线信任度",
        description="读取某个 QQ 在 N.E.K.O 主线里的信任档案摘要。",
        input_schema={
            "type": "object",
            "properties": {"qq": {"type": "string"}},
            "required": ["qq"],
        },
        timeout=30.0,
    )
    async def trust_profile(self, qq: str, **_):
        try:
            row = await self.trust.fetch(str(qq))
            return Ok({"ok": True, "profile": row})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取信任度失败: {exc}"))

    @plugin_entry(
        id="trust_adjust",
        name="手动增减信任度",
        description="在本插件内为指定 QQ 增加/减少信任度偏移（不写回主线）。delta 可为负数。",
        input_schema={
            "type": "object",
            "properties": {
                "qq": {"type": "string"},
                "delta": {"type": "number"},
            },
            "required": ["qq", "delta"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def trust_adjust(self, qq: str, delta: float, **_):
        try:
            row = await self.trust.adjust(str(qq), float(delta))
            return Ok({"ok": True, "profile": row})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"调整信任度失败: {exc}"))

    @plugin_entry(
        id="dependency_set",
        name="修改依赖度",
        description="直接设置某个 QQ 的依赖度分数（仅插件界面使用）。",
        input_schema={
            "type": "object",
            "properties": {
                "qq": {"type": "string"},
                "value": {"type": "number"},
            },
            "required": ["qq", "value"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def dependency_set(self, qq: str, value: float, **_):
        try:
            score = self.dependency.set_manual(str(qq), float(value))
            over, severe = self.dependency.thresholds()
            band = "严重依赖" if score >= severe else ("过度依赖" if score >= over else "正常")
            return Ok({"ok": True, "qq": str(qq), "value": score, "band": band})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"设置失败: {exc}"))

    @plugin_entry(
        id="dependency_adjust",
        name="手动增减依赖度",
        description="为指定 QQ 增加/减少依赖度分数（仅插件界面使用；可按界面选择发汇报/排队提醒）。",
        input_schema={
            "type": "object",
            "properties": {
                "qq": {"type": "string"},
                "delta": {"type": "number"},
                "report": {"type": "boolean", "default": False},
                "remind": {"type": "boolean", "default": False},
            },
            "required": ["qq", "delta"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def dependency_adjust(self, qq: str, delta: float, report: bool = False, remind: bool = False, **_):
        try:
            result = await self.dependency.manual_adjust(str(qq), float(delta), bool(report), bool(remind))
            score = float(result.get("after", self.dependency.get(str(qq))))
            over, severe = self.dependency.thresholds()
            band = "严重依赖" if score >= severe else ("过度依赖" if score >= over else "正常")
            return Ok({"ok": True, "qq": str(qq), "value": score, "band": band, **result})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"调整失败: {exc}"))

    @plugin_entry(
        id="dependency_lock",
        name="锁定/解锁依赖度",
        description="锁定后模型不再改变该 QQ 的依赖度；手动编辑仍可用。",
        input_schema={
            "type": "object",
            "properties": {
                "qq": {"type": "string"},
                "locked": {"type": "boolean", "default": True},
            },
            "required": ["qq"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def dependency_lock(self, qq: str, locked: bool = True, **_):
        try:
            state = self.dependency.set_locked(str(qq), bool(locked))
            return Ok({"ok": True, "qq": str(qq), "locked": state})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"锁定失败: {exc}"))

    @plugin_entry(
        id="behavior_rule_add",
        name="新增行为准则",
        description="新增一条行为准则：scope=receive/send，level=must/may/avoid/never。",
        input_schema={
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["receive", "send"]},
                "level": {"type": "string", "enum": ["must", "may", "avoid", "never"]},
                "text": {"type": "string"},
            },
            "required": ["scope", "level", "text"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def behavior_rule_add(self, scope: str, level: str, text: str, **_):
        try:
            rule = self.behavior.add_rule(str(scope), str(level), str(text))
            return Ok({"ok": True, "rule": rule, "rules": self.behavior.rules()})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"新增失败: {exc}"))

    @plugin_entry(
        id="behavior_rule_delete",
        name="删除行为准则",
        description="按规则 id 删除一条行为准则。",
        input_schema={
            "type": "object",
            "properties": {"rule_id": {"type": "string"}},
            "required": ["rule_id"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def behavior_rule_delete(self, rule_id: str, **_):
        try:
            removed = self.behavior.delete_rule(str(rule_id))
            return Ok({"ok": removed, "rules": self.behavior.rules()})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"删除失败: {exc}"))

    @plugin_entry(
        id="behavior_check",
        name="测试发送前审查",
        description="用当前模型对一段草稿跑一遍发送前行为准则审查，返回违规项。",
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "chat_type": {"type": "string", "enum": ["group", "private"], "default": "private"},
                "chat_id": {"type": "string", "default": ""},
            },
            "required": ["text"],
        },
        timeout=120.0,
        metadata={"agent_hidden": True},
    )
    async def behavior_check(self, text: str, chat_type: str = "private", chat_id: str = "", **_):
        try:
            provider = self.llm.resolve(str(chat_type or "private"), str(chat_id or ""))
            review = await self.behavior.review(str(text or ""), provider)
            return Ok(review)
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"审查失败: {exc}"))

    @plugin_entry(
        id="blacklist_add",
        name="手动记一次小黑屋",
        description="手动给某个 QQ 记一次违规记录，必须写理由。",
        input_schema={
            "type": "object",
            "properties": {
                "qq": {"type": "string"},
                "reason": {"type": "string"},
                "name": {"type": "string", "default": ""},
            },
            "required": ["qq", "reason"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def blacklist_add(self, qq: str, reason: str, name: str = "", **_):
        try:
            if not str(reason or "").strip():
                return Err(SdkError("理由不能为空"))
            result = self.behavior.add_strike(str(qq), str(reason), by="manual", name=str(name or ""))
            return Ok(result)
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"记录失败: {exc}"))

    @plugin_entry(
        id="blacklist_delete",
        name="删除一条小黑屋记录",
        description="按序号删除某个 QQ 的一条违规记录（从 0 开始，对应界面列表）。",
        input_schema={
            "type": "object",
            "properties": {
                "qq": {"type": "string"},
                "index": {"type": "integer"},
            },
            "required": ["qq", "index"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def blacklist_delete(self, qq: str, index: int, **_):
        try:
            return Ok(self.behavior.delete_strike(str(qq), int(index)))
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"删除失败: {exc}"))

    @plugin_entry(
        id="blacklist_clear",
        name="清空小黑屋",
        description="清空某个 QQ 的全部违规记录，立即解除拦截。",
        input_schema={
            "type": "object",
            "properties": {"qq": {"type": "string"}},
            "required": ["qq"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def blacklist_clear(self, qq: str, **_):
        try:
            return Ok(self.behavior.clear(str(qq)))
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"清空失败: {exc}"))

    @plugin_entry(
        id="debug_dependency_parse",
        name="调试依赖度标记",
        description="解析一段文本里的 <dependency> 标记，返回剥离后的文本、变化值和理由。",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        metadata={"agent_hidden": True},
        timeout=10.0,
    )
    async def debug_dependency_parse(self, text: str = "", **_):
        cleaned, delta, reason = extract_dependency(str(text or ""))
        return Ok({"cleaned": cleaned, "delta": delta, "reason": reason})

    @plugin_entry(
        id="debug_favor",
        name="调试好感度计算",
        description="不经过 QQ，直接跑一次 bot 好感度调整（含难度折扣与每日上限）。",
        input_schema={
            "type": "object",
            "properties": {
                "qq": {"type": "string"},
                "delta": {"type": "number", "default": 0},
            },
            "required": ["qq"],
        },
        metadata={"agent_hidden": True},
        timeout=30.0,
    )
    async def debug_favor(self, qq: str, delta: float = 0, **_):
        try:
            report = self.favor.adjust(str(qq), float(delta))
            return Ok(
                {
                    "report": report,
                    "value": self.favor.get(str(qq)),
                    "band": self.favor.band(str(qq)),
                    "daily": self.favor.daily_state(str(qq)),
                    "growth_factor": round(self.favor.growth_factor(str(qq)), 4),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"调试失败: {exc}"))

    @plugin_entry(
        id="debug_favor_parse",
        name="调试好感标记解析",
        description="把一段模型回复交给好感标记解析器，返回清理后的文本与识别到的变化值。",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        metadata={"agent_hidden": True},
        timeout=30.0,
    )
    async def debug_favor_parse(self, text: str = "", **_):
        try:
            cleaned, delta = extract_favor_delta(str(text or ""))
            return Ok({"cleaned": cleaned, "delta": delta})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"解析失败: {exc}"))

    @plugin_entry(
        id="debug_prompt",
        name="调试提示词",
        description="返回某个会话/说话人当前会收到的系统提示词，用来检查好感阶段规则是否生效。",
        input_schema={
            "type": "object",
            "properties": {
                "chat_type": {"type": "string", "enum": ["group", "private"], "default": "private"},
                "chat_id": {"type": "string", "default": ""},
                "qq": {"type": "string", "default": ""},
            },
        },
        metadata={"agent_hidden": True},
        timeout=30.0,
    )
    async def debug_prompt(self, chat_type: str = "private", chat_id: str = "", qq: str = "", **_):
        try:
            trust = await self.trust.get(qq) if qq else None
            prompt = self.persona.system_prompt(chat_type, chat_id, qq or None, trust)
            return Ok(
                {
                    "prompt": prompt,
                    "favor": self.favor.get(qq) if qq else None,
                    "band": self.favor.band(qq) if qq else None,
                    "stage_block": self.favor.stage_block(qq, trust) if qq else "",
                }
            )
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取失败: {exc}"))

    # -- qzone -------------------------------------------------------------
    @plugin_entry(id="qzone_status", name="QQ空间状态", description="查看QQ空间 cookie、今日发布数与下次时间。", timeout=60.0)
    async def qzone_status(self, **_):
        try:
            return Ok(await self.qzone.status())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取失败: {exc}"))

    @plugin_entry(
        id="qzone_feeds",
        name="看QQ空间动态",
        description="读取指定 QQ（默认自己）的最近说说。",
        input_schema={
            "type": "object",
            "properties": {
                "uin": {"type": "string", "description": "目标QQ，留空看自己"},
                "limit": {"type": "integer", "description": "条数"},
            },
        },
        timeout=60.0,
    )
    async def qzone_feeds(self, uin: str = "", limit: int = 10, **_):
        try:
            return Ok(await self.qzone.feeds(uin or None, int(limit or 10)))
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取失败: {exc}"))

    @plugin_entry(
        id="qzone_post",
        name="发QQ空间说说",
        description="直接发布一条说说（不经过模型）。",
        input_schema={
            "type": "object",
            "properties": {"content": {"type": "string"}},
            "required": ["content"],
        },
        timeout=60.0,
        metadata={"agent_hidden": True},
    )
    async def qzone_post(self, content: str, **_):
        try:
            return Ok(await self.qzone.publish(str(content)))
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"发布失败: {exc}"))

    @plugin_entry(
        id="qzone_generate",
        name="让模型写一条说说",
        description="用当前人设生成一条说说文本，先放进设置页的输入框，由使用者确认后再发布。",
        timeout=120.0,
        metadata={"agent_hidden": True},
    )
    async def qzone_generate(self, **_):
        try:
            return Ok(await self.qzone.generate())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"生成失败: {exc}"))

    # -- bilibili ----------------------------------------------------------
    @plugin_entry(id="bili_status", name="B站状态", description="查看B站账号、今日运行次数与最近记录。", timeout=60.0)
    async def bili_status(self, **_):
        try:
            return Ok(await self.bili.status())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取失败: {exc}"))

    @plugin_entry(id="bili_run", name="立即刷B站", description="立刻执行一轮刷B站（看视频、按设置点赞/评论）。", timeout=300.0)
    async def bili_run(self, **_):
        try:
            return Ok(await self.bili.run_once())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"执行失败: {exc}"))

    # -- mail --------------------------------------------------------------
    @plugin_entry(id="mail_status", name="邮箱状态", description="查看QQ邮箱配置、限速与最近邮件。", timeout=60.0)
    async def mail_status(self, **_):
        try:
            return Ok(await self.mail.status())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取失败: {exc}"))

    @plugin_entry(id="mail_check", name="立即查收邮件", description="立刻检查收件箱并按设置自动回复。", timeout=180.0)
    async def mail_check(self, **_):
        try:
            return Ok(await self.mail.check(force=True))
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"查收失败: {exc}"))

    @plugin_entry(id="mail_bindings", name="邮箱绑定", description="查看邮箱与 QQ 的绑定关系。", timeout=30.0)
    async def mail_bindings(self, **_):
        try:
            return Ok({"bindings": self.mail.bindings()})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取失败: {exc}"))

    @plugin_entry(id="mail_unbind", name="解绑邮箱", description="解除一个邮箱与 QQ 的绑定。", timeout=30.0)
    async def mail_unbind(self, email: str = "", **_):
        try:
            if not (email or "").strip():
                return Err(SdkError("请填写要解绑的邮箱地址"))
            return Ok(self.mail.unbind(email.strip()))
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"解绑失败: {exc}"))

    @plugin_entry(id="mail_reset_quota", name="重置邮箱额度", description="把邮箱读取的限速计数清零。", timeout=30.0)
    async def mail_reset_quota(self, **_):
        try:
            return Ok(self.mail.reset_quota())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"重置失败: {exc}"))

    @plugin_entry(
        id="mail_test_send",
        name="测试发信",
        description="用当前邮箱配置给指定地址发一封测试邮件，验证 SMTP 授权码是否可用。",
        timeout=90.0,
        input_schema={
            "type": "object",
            "properties": {"to": {"type": "string"}},
        },
        metadata={"agent_hidden": True},
    )
    async def mail_test_send(self, to: str = "", **_):
        try:
            result = await self.mail.test_send(to)
            if not result.get("ok"):
                return Err(SdkError(str(result.get("error") or "未知错误")))
            return Ok(result)
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"测试发信失败: {exc}"))

    @plugin_entry(id="report_status", name="汇报状态", description="查看汇报开关、关键词、等待时间、收件方式与最近一次汇报。", timeout=60.0)
    async def report_status(self, **_):
        try:
            return Ok(self.report.status())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取汇报状态失败: {exc}"))

    @plugin_entry(
        id="report_preview",
        name="预览汇报",
        description="调试用：把某个会话最近 24 小时的记录整理成汇报草稿，但不发送。",
        timeout=120.0,
        input_schema={
            "type": "object",
            "properties": {
                "chat_type": {"type": "string", "enum": ["private", "group"], "default": "group"},
                "chat_id": {"type": "string"},
                "limit": {"type": "integer", "default": 80},
            },
            "required": ["chat_id"],
        },
        metadata={"agent_hidden": True},
    )
    async def report_preview(self, chat_type: str = "group", chat_id: str = "", limit: int = 80, **_):
        try:
            if not str(chat_id or "").strip():
                return Err(SdkError("请填写群号或 QQ 号"))
            return Ok(await self.report.preview(chat_type, chat_id, limit))
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"预览失败: {exc}"))

    @plugin_entry(
        id="report_now",
        name="立即汇报",
        description="调试用：跳过等待，把某个会话最近 24 小时的记录汇总后发给主人。",
        timeout=240.0,
        input_schema={
            "type": "object",
            "properties": {
                "chat_type": {"type": "string", "enum": ["private", "group"], "default": "group"},
                "chat_id": {"type": "string"},
            },
        },
        metadata={"agent_hidden": True},
    )
    async def report_now(self, chat_type: str = "group", chat_id: str = "", **_):
        try:
            chat_id = str(chat_id or "").strip()
            if not chat_id:
                latest = self.sqlite.latest_chat()
                if not latest:
                    return Err(SdkError("还没有任何聊天记录，先让 bot 收到一条消息再试"))
                chat_type = latest.get("chat_type") or chat_type
                chat_id = str(latest.get("chat_id") or "")
            self.report.cancel_pending(chat_type, chat_id)
            outcome = await self.report.force(chat_type, chat_id)
            if not outcome.get("ok"):
                detail = outcome.get("error") or "发送失败，请检查汇报渠道配置"
                return Err(SdkError(f"汇报已生成，但发送失败：{detail}"))
            return Ok(outcome)
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"汇报失败: {exc}"))

    @plugin_entry(
        id="debug_mail_compose",
        name="测试邮件回复",
        description="调试用：给一封模拟来信生成回信正文，不发送邮件。",
        timeout=120.0,
        metadata={"agent_hidden": True},
    )
    async def debug_mail_compose(self, subject: str = "", body: str = "", qq: str = "", **_):
        try:
            text = await self.mail._compose_reply("tester@example.com", subject or "测试邮件", body or "", qq=qq or None)
            return Ok({"reply": text, "favor_tag": "<favor" in (text or "").lower()})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"生成失败: {exc}"))

    @plugin_entry(
        id="debug_image_send",
        name="测试生图并发送",
        description="跳过 QQ 消息入口，直接用 /生图 的完整流程生成一张图并发送到指定会话，用来验证发送链路。",
        input_schema={
            "type": "object",
            "properties": {
                "chat_type": {"type": "string", "enum": ["private", "group"]},
                "chat_id": {"type": "string", "description": "群号或对方QQ号"},
                "prompt": {"type": "string"},
            },
            "required": ["chat_type", "chat_id", "prompt"],
        },
        metadata={"agent_hidden": True},
        timeout=300.0,
    )
    async def debug_image_send(self, chat_type: str, chat_id: str, prompt: str, **_):
        try:
            await self.bot._handle_image(chat_type, str(chat_id), "", "测试", "/生图 " + str(prompt), None)
            return Ok({"ok": True, "last_reply": self.bot.last_reply, "stats": dict(self.bot.stats)})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"测试生图失败: {exc}"))

    @plugin_entry(
        id="sleep_status",
        name="深夜私聊统计",
        description="查看某个 QQ 的深夜私聊次数、最长一晚时长，以及当前是否满足提醒条件。",
        input_schema={
            "type": "object",
            "properties": {"qq": {"type": "string"}},
            "required": ["qq"],
        },
        timeout=20.0,
    )
    async def sleep_status(self, qq: str, **_):
        try:
            return Ok(self.sleep.status(qq))
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取深夜统计失败: {exc}"))

    # -- chats -------------------------------------------------------------
    @plugin_entry(
        id="chat_overview",
        name="聊天总览",
        description="按最近活跃排序列出所有私聊/群聊，以及收到多少条、回复多少条、最近一句话。",
        input_schema={
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}},
        },
        timeout=30.0,
    )
    async def chat_overview(self, limit: int = 50, **_):
        try:
            chats = self.sqlite.chat_overview(limit)
            return Ok({"chats": chats, "count": len(chats)})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取聊天列表失败: {exc}"))

    @plugin_entry(
        id="chat_messages",
        name="聊天记录",
        description="读取某个私聊/群聊最近的聊天记录。",
        input_schema={
            "type": "object",
            "properties": {
                "chat_type": {"type": "string", "enum": ["private", "group"]},
                "chat_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 300, "default": 80},
            },
            "required": ["chat_type", "chat_id"],
        },
        timeout=30.0,
    )
    async def chat_messages(self, chat_type: str, chat_id: str, limit: int = 80, **_):
        try:
            rows = self.sqlite.recent_messages(chat_type, chat_id, limit)
            return Ok({"chat_type": chat_type, "chat_id": str(chat_id), "rows": rows, "count": len(rows)})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取聊天记录失败: {exc}"))

    @plugin_entry(
        id="image_presets",
        name="生图预设词库",
        description="查看已导入的生图预设角色（旧机器人迁移过来的词库）。",
        timeout=30.0,
    )
    async def image_presets(self, **_):
        try:
            candidates = [
                Path(self.plugin_dir) / "assets" / "image-presets.json",
                self.data_dir / "presets" / "image-presets.json",
            ]
            path = next((p for p in candidates if p.exists()), None)
            if path is None:
                return Ok({"presets": [], "count": 0, "note": "还没有导入预设词库"})
            data = json.loads(path.read_text(encoding="utf-8"))
            presets = data.get("presets") or []
            return Ok(
                {
                    "presets": [
                        {"name": p.get("name", ""), "aliases": p.get("aliases", []), "appearance": p.get("appearance", "")}
                        for p in presets
                    ],
                    "count": len(presets),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取预设词库失败: {exc}"))

    @plugin_entry(
        id="debug_image_resolve",
        name="解析生图预设",
        description="输入一段生图描述，查看匹配到的预设和最终 prompt（不消耗额度）。",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        metadata={"agent_hidden": True},
        timeout=30.0,
    )
    async def debug_image_resolve(self, text: str, **_):
        try:
            detail = self.image.resolve_prompt_detailed(str(text or ""))
            return Ok({"preset": detail.get("preset", ""), "prompt": detail.get("prompt", ""),
                       "omitted": detail.get("omitted", []), "kept": detail.get("kept", [])})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"解析失败: {exc}"))

    @plugin_entry(
        id="image_status",
        name="生图状态",
        description="查看生图开关、模型、预设词库数量与四个时间窗的剩余额度。",
        timeout=30.0,
    )
    async def image_status(self, **_):
        try:
            return Ok(self.image.status())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取生图状态失败: {exc}"))

    @plugin_entry(
        id="image_test",
        name="试画一张",
        description="用当前图像提供方生成一张图，验证 /生图 是否可用（会消耗一次额度）。",
        input_schema={
            "type": "object",
            "properties": {"prompt": {"type": "string"}},
            "required": ["prompt"],
        },
        timeout=240.0,
        metadata={"agent_hidden": True},
    )
    async def image_test(self, prompt: str, **_):
        try:
            result = await self.image.generate(prompt, qq="test")
            return Ok(
                {
                    "ok": True,
                    "prompt": result["prompt"],
                    "preset": result["preset"],
                    "model": result["model"],
                    "path": result["path"],
                    "quota": result["quota"],
                }
            )
        except ImageError as exc:
            return Err(SdkError(str(exc)))
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"试画失败: {exc}"))

    @plugin_entry(
        id="image_reset_quota",
        name="重置生图额度",
        description="重置生图计数：传 window 只清对应时间窗（ten_minutes/five_hours/day/week），不传清全部。",
        input_schema={
            "type": "object",
            "properties": {"window": {"type": "string", "default": ""}},
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def image_reset_quota(self, window: str = "", **_):
        try:
            return Ok(self.image.reset_quota(str(window or "")))
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"重置失败: {exc}"))

    @plugin_entry(id="reply_quota_status", name="查看回复额度", description="查看 10 分钟 / 1 小时 / 5 小时 / 1 天的回复条数额度。", timeout=30.0)
    async def reply_quota_status(self, **_):
        return Ok(self.reply_quota.status())

    @plugin_entry(
        id="reply_reset_quota",
        name="重置回复额度",
        description="传 window 只清对应时间窗（ten_minutes/hour/five_hours/day），不传清全部。",
        input_schema={
            "type": "object",
            "properties": {"window": {"type": "string", "default": ""}},
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def reply_reset_quota(self, window: str = "", **_):
        try:
            return Ok(self.reply_quota.reset(str(window or "")))
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"重置失败: {exc}"))

    # -- memory ------------------------------------------------------------
    @plugin_entry(
        id="memory_window",
        name="预览记忆窗口",
        description="查看某个群/私聊在唤醒后实际会带进模型的聊天记录。",
        input_schema={
            "type": "object",
            "properties": {
                "chat_type": {"type": "string", "enum": ["private", "group"]},
                "chat_id": {"type": "string"},
            },
            "required": ["chat_type", "chat_id"],
        },
        timeout=30.0,
    )
    async def memory_window(self, chat_type: str, chat_id: str, **_):
        try:
            rows = self.memory.window(chat_type, chat_id)
            return Ok(
                {
                    "count": len(rows),
                    "mode": self.cfg.get("group_memory.mode", "messages"),
                    "transcript": self.memory.transcript(rows, self.persona.name()),
                    "rows": rows,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取失败: {exc}"))

    @plugin_entry(
        id="memory_add",
        name="添加记忆",
        description="手动给某个群或个人添加一条长期记忆。",
        input_schema={
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["group", "personal"]},
                "scope_id": {"type": "string", "description": "群号或QQ号"},
                "text": {"type": "string"},
                "kind": {"type": "string", "description": "note/manual/summary"},
            },
            "required": ["scope", "scope_id", "text"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def memory_add(self, scope: str, scope_id: str, text: str, kind: str = "manual", **_):
        try:
            memory_id = self.memory.add_note(scope, scope_id, str(text), kind=kind or "manual")
            return Ok({"ok": True, "id": memory_id})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"添加失败: {exc}"))

    @plugin_entry(
        id="memory_overview",
        name="全部记忆",
        description="按会话分组返回所有长期记忆，用于设置页默认展示。",
        input_schema={
            "type": "object",
            "properties": {"limit": {"type": "integer"}},
        },
        timeout=30.0,
    )
    async def memory_overview(self, limit: int = 1000, **_):
        try:
            return Ok(self.memory.overview(int(limit)))
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取记忆失败: {exc}"))

    @plugin_entry(
        id="memory_list",
        name="列出记忆",
        description="列出一个群或个人保存的长期记忆。",
        input_schema={
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["group", "personal"]},
                "scope_id": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["scope", "scope_id"],
        },
        timeout=30.0,
    )
    async def memory_list(self, scope: str, scope_id: str, limit: int = 50, **_):
        try:
            if str(scope) == "personal":
                rows = self.memory.personal_notes(scope_id, int(limit or 50))
            else:
                rows = self.memory.group_notes(scope_id, int(limit or 50))
            return Ok({"rows": rows, "stats": self.memory.stats()})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取失败: {exc}"))

    @plugin_entry(
        id="memory_delete",
        name="删除记忆",
        description="按 id 删除一条记忆。",
        input_schema={
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def memory_delete(self, id: int, **_):
        try:
            self.memory.delete_note(int(id))
            return Ok({"ok": True})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"删除失败: {exc}"))

    @plugin_entry(
        id="memory_update",
        name="编辑记忆",
        description="改写一条已有记忆的内容。",
        input_schema={
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "text": {"type": "string"},
            },
            "required": ["id", "text"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def memory_update(self, id: int, text: str, **_):
        try:
            if not self.memory.update_note(int(id), text):
                return Err(SdkError("没有找到这条记忆，或内容为空"))
            return Ok({"ok": True})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"保存失败: {exc}"))

    @plugin_entry(
        id="memory_compress",
        name="整理记忆",
        description="把旧记忆合并压缩成归档笔记；scope=all 时分别整理群记忆和个人记忆。",
        input_schema={
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["all", "group", "personal"]},
                "scope_id": {"type": "string"},
                "force": {"type": "boolean"},
            },
        },
        timeout=300.0,
        metadata={"agent_hidden": True},
    )
    async def memory_compress(self, scope: str = "all", scope_id: str = "", force: bool = True, **_):
        try:
            scope = str(scope or "all")
            if scope in ("group", "personal") and str(scope_id or "").strip():
                result = await self.memory.compress_scope(scope, str(scope_id).strip(), force=bool(force))
            else:
                result = await self.memory.compress_all(scope if scope in ("group", "personal") else "all", force=bool(force))
            if not result.get("ok"):
                return Err(SdkError(result.get("error") or result.get("skipped") or "没有可以整理的记忆"))
            return Ok(result)
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"整理失败: {exc}"))

    @plugin_entry(
        id="memory_compress_status",
        name="整理状态",
        description="查看自动整理记忆的开关、阈值、上次整理结果。",
        timeout=30.0,
    )
    async def memory_compress_status(self, **_):
        try:
            return Ok(self.memory.compress_status())
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"读取失败: {exc}"))

    @plugin_entry(
        id="memory_clear",
        name="清空记忆",
        description="清空一个群或一个人的长期记忆。",
        input_schema={
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["group", "personal"]},
                "scope_id": {"type": "string"},
            },
            "required": ["scope", "scope_id"],
        },
        timeout=30.0,
        metadata={"agent_hidden": True},
    )
    async def memory_clear(self, scope: str, scope_id: str, **_):
        try:
            self.memory.clear(scope, scope_id)
            return Ok({"ok": True})
        except Exception as exc:  # noqa: BLE001
            return Err(SdkError(f"清空失败: {exc}"))
