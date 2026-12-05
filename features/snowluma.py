"""SnowLuma guided deploy / lifecycle.

SnowLuma is a QQ client with an OneBot 11 gateway. Its EULA only allows the
official package to be installed by hand (no automated download/unpack, no
bundling) unless the author granted written permission, so this module never
downloads or extracts it. It takes an already extracted folder, starts the
bundled Node runtime in the background, generates the WebUI password on the
first run, and reads the OneBot WS endpoint out of SnowLuma's own config so
the connection fields can be filled without copying tokens around.

Nothing here pre-fills a QQ number: the account is whatever the user signs in
with inside SnowLuma's own WebUI.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Dict, Optional

import aiohttp

DOWNLOAD_PAGE = "https://github.com/SnowLuma/SnowLuma/releases/latest"
_ASCII_PATH = re.compile(r"^[\x00-\x7f]+$")
_SPAWN_FLAGS = 0
if sys.platform == "win32":
    _SPAWN_FLAGS = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )


class SnowLumaError(RuntimeError):
    pass


def _password() -> str:
    """A password SnowLuma accepts: 10+ chars, mixed case, digit and symbol."""
    return "Aa1!" + secrets.token_urlsafe(12)


class SnowLumaService:
    def __init__(self, plugin):
        self.plugin = plugin
        self.data_dir: Path = plugin.data_dir
        self._proc: Optional[subprocess.Popen] = None
        self._pid_file = self.data_dir / "snowluma.pid"
        self._log_path = self.data_dir / "snowluma.log"
        self._last_error = ""
        self._started_at = 0.0

    # -- config helpers ----------------------------------------------------
    def _cfg(self, key: str, default: Any = "") -> Any:
        try:
            return self.plugin.cfg.get(f"snowluma.{key}", default)
        except Exception:  # noqa: BLE001
            return default

    async def _save_cfg(self, patch: Dict[str, Any]) -> None:
        await self.plugin.cfg.update({"snowluma": patch})

    def port(self) -> int:
        try:
            value = int(self._cfg("webui_port", 5099) or 5099)
        except (TypeError, ValueError):
            value = 5099
        return value if 0 < value < 65536 else 5099

    def webui_url(self) -> str:
        return f"http://127.0.0.1:{self.port()}/"

    # -- install detection -------------------------------------------------
    def detect(self) -> Dict[str, Any]:
        raw = str(self._cfg("dir", "") or "").strip().strip('"').strip("'")
        if not raw:
            return {"configured": False, "installed": False, "dir": "", "reason": "还没填 SnowLuma 目录"}
        path = Path(raw)
        if not path.is_absolute():
            return {"configured": True, "installed": False, "dir": raw, "reason": "请填绝对路径，例如 C:\\SnowLuma"}
        if not _ASCII_PATH.match(str(path)):
            return {
                "configured": True,
                "installed": False,
                "dir": str(path),
                "reason": "目录里不要有中文或特殊字符，SnowLuma 在非纯英文路径下可能看不到 QQ 进程",
            }
        if not path.is_dir():
            return {"configured": True, "installed": False, "dir": str(path), "reason": "目录不存在，请确认解压位置"}
        entry = path / "index.mjs"
        if not entry.is_file():
            return {
                "configured": True,
                "installed": False,
                "dir": str(path),
                "reason": "这个目录里没有 index.mjs，请解压到 SnowLuma 根目录（不是外层的压缩包目录）",
            }
        node = path / "node.exe"
        release = self._read_json(path / "release.json") or {}
        return {
            "configured": True,
            "installed": True,
            "dir": str(path),
            "entry": str(entry),
            "node": str(node) if node.is_file() else "",
            "version": str(release.get("version") or ""),
            "reason": "",
        }

    @staticmethod
    def _read_json(path: Path) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None

    # -- runtime -----------------------------------------------------------
    async def running(self, timeout: float = 1.5) -> bool:
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout)
            ) as session:
                async with session.get(self.webui_url() + "api/status") as resp:
                    return resp.status < 500
        except Exception:  # noqa: BLE001
            return False

    def _env(self) -> Dict[str, str]:
        env = dict(os.environ)
        for key in ("ELECTRON_RUN_AS_NODE", "NODE_OPTIONS", "SNOWLUMA_HOOK_AUTOLOAD_ALL",
                    "SNOWLUMA_WEBUI_BOOTSTRAP_PASSWORD"):
            env.pop(key, None)
        env["SNOWLUMA_HOOK_AUTOLOAD"] = "0"
        env["SNOWLUMA_UPDATE_CHECK"] = "0"
        return env

    def _tail(self, limit: int = 40) -> str:
        try:
            lines = self._log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        return "\n".join(line for line in lines[-limit:] if line.strip())

    def _alive_pid(self) -> int:
        if self._proc is not None and self._proc.poll() is None:
            return int(self._proc.pid or 0)
        try:
            pid = int(self._pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return 0
        if not pid:
            return 0
        if sys.platform == "win32":
            try:
                out = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                    capture_output=True, text=True, timeout=5, creationflags=_SPAWN_FLAGS,
                ).stdout or ""
                return pid if str(pid) in out else 0
            except Exception:  # noqa: BLE001
                return 0
        try:
            os.kill(pid, 0)
            return pid
        except OSError:
            return 0

    async def start(self, timeout: float = 45.0) -> Dict[str, Any]:
        if sys.platform != "win32":
            return {"ok": False, "message": "SnowLuma 目前只支持 Windows"}
        info = self.detect()
        if not info.get("installed"):
            return {"ok": False, "message": info.get("reason") or "没有找到 SnowLuma"}
        if await self.running():
            return {"ok": True, "message": "SnowLuma 已经在运行", "started": False}
        node = info.get("node") or ""
        if not node:
            return {"ok": False, "message": "目录里没有 node.exe，请下载官方完整包（不要用 lite 包）"}
        cfg_dir = Path(info["dir"]) / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        env = self._env()
        password = str(self._cfg("webui_password", "") or "")
        # SnowLuma only accepts a bootstrap password until its own credential
        # file exists. Generate one on the first run and keep it in our config.
        if not (cfg_dir / "webui.json").exists():
            if not password:
                password = _password()
                await self._save_cfg({"webui_password": password})
            env["SNOWLUMA_WEBUI_BOOTSTRAP_PASSWORD"] = password
        log = open(self._log_path, "ab", buffering=0)
        log.write(f"\n--- start {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
        try:
            self._proc = subprocess.Popen(
                [node, "index.mjs"],
                cwd=info["dir"],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                creationflags=_SPAWN_FLAGS,
            )
        except OSError as exc:
            self._last_error = f"启动失败：{exc}"
            return {"ok": False, "message": self._last_error}
        finally:
            try:
                log.close()
            except OSError:
                pass
        self._started_at = time.time()
        try:
            self._pid_file.write_text(str(self._proc.pid), encoding="utf-8")
        except OSError:
            pass
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                self._last_error = f"SnowLuma 启动后马上退出了（code {self._proc.returncode}）"
                return {"ok": False, "message": self._last_error, "log": self._tail(20)}
            if await self.running(timeout=1.0):
                return {"ok": True, "message": "已启动", "started": True, "pid": self._proc.pid}
            await asyncio.sleep(1.0)
        self._last_error = "等了 45 秒控制台还没起来，请看一下日志"
        return {"ok": False, "message": self._last_error, "log": self._tail(20)}

    async def stop(self) -> Dict[str, Any]:
        running = await self.running()
        owned = self._proc is not None and self._proc.poll() is None
        if not running and not owned:
            self._remove_pid()
            return {"ok": True, "message": "SnowLuma 没有在运行"}
        if not owned:
            return {"ok": False, "message": "这个 SnowLuma 不是本插件启动的，请在它自己的窗口里关闭"}
        pid = self._alive_pid()
        try:
            self._proc.terminate()
        except OSError:
            pass
        for _ in range(20):
            await asyncio.sleep(0.5)
            if not await self.running(timeout=0.6):
                break
        if await self.running(timeout=0.6):
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True, timeout=10, creationflags=_SPAWN_FLAGS,
                )
            except Exception:  # noqa: BLE001
                pass
        self._remove_pid()
        self._proc = None
        return {"ok": True, "message": "已停止"}

    def _remove_pid(self) -> None:
        try:
            self._pid_file.unlink(missing_ok=True)
        except OSError:
            pass

    # -- OneBot endpoint ---------------------------------------------------
    def read_endpoint(self) -> Dict[str, Any]:
        info = self.detect()
        if not info.get("installed"):
            return {"found": False, "ws_url": "", "token": "", "reason": info.get("reason", "")}
        cfg_dir = Path(info["dir"]) / "config"
        bot_qq = str(self.plugin.cfg.get("bot.qq", "") or "").strip()
        sources: list = []
        per_file = cfg_dir / f"onebot_{bot_qq}.json" if bot_qq else None
        per = self._read_json(per_file) if per_file is not None else None
        if isinstance(per, dict) and per.get("mode") == "snapshot":
            sources = [per]
        else:
            sources = [self._read_json(cfg_dir / "onebot.json"), per]
        # No bot QQ configured yet: SnowLuma writes one file per signed-in
        # account, so take it only when exactly one exists.
        if not bot_qq:
            candidates = sorted(cfg_dir.glob("onebot_*.json"))
            if len(candidates) == 1:
                sources.append(self._read_json(candidates[0]))
        ws = None
        for item in sources:
            if not isinstance(item, dict):
                continue
            servers = (item.get("networks") or {}).get("wsServers") or []
            picked = next((s for s in servers if isinstance(s, dict) and s.get("enable") is not False), None)
            if picked is None and servers:
                picked = servers[0]
            if picked:
                ws = picked
        if not ws:
            return {"found": False, "ws_url": "", "token": "", "reason": "SnowLuma 里还没有启用 OneBot WebSocket 服务器"}
        host = str(ws.get("host") or "127.0.0.1")
        if host in ("0.0.0.0", "::", "::1"):
            host = "127.0.0.1"
        port = ws.get("port") or 8089
        path = str(ws.get("path") or "/")
        if not path.startswith("/"):
            path = "/" + path
        url = f"ws://{host}:{port}{path if path != '/' else ''}"
        return {"found": True, "ws_url": url, "token": str(ws.get("accessToken") or ""), "reason": ""}

    # -- actions -----------------------------------------------------------
    async def deploy(self, directory: Optional[str] = None) -> Dict[str, Any]:
        if directory is not None:
            cleaned = str(directory).strip().strip('"').strip("'").rstrip("\\/")
            await self._save_cfg({"dir": cleaned})
        info = self.detect()
        if not info.get("installed"):
            return {"ok": False, "message": info.get("reason", "SnowLuma 没有安装"), "installed": False}
        result = await self.start()
        if not result.get("ok"):
            return {"ok": False, "message": result.get("message", "启动失败"), "log": result.get("log", ""), "installed": True}
        endpoint = self.read_endpoint()
        return {
            "ok": True,
            "message": "SnowLuma 已启动",
            "started": result.get("started", False),
            "endpoint": endpoint,
            "webui_url": self.webui_url(),
            "password_set": bool(self._cfg("webui_password", "")),
            "installed": True,
        }

    async def status(self) -> Dict[str, Any]:
        info = self.detect()
        endpoint = self.read_endpoint() if info.get("installed") else {}
        webui_configured = bool(
            info.get("installed") and (Path(info["dir"]) / "config" / "webui.json").exists()
        )
        return {
            "configured": bool(info.get("configured")),
            "installed": bool(info.get("installed")),
            "dir": info.get("dir", ""),
            "version": info.get("version", ""),
            "reason": info.get("reason", ""),
            "running": await self.running() if info.get("installed") else False,
            "webui_url": self.webui_url(),
            "port": self.port(),
            "pid": self._alive_pid(),
            "password_set": bool(self._cfg("webui_password", "")),
            "webui_configured": webui_configured,
            "endpoint": {
                "found": bool(endpoint.get("found")),
                "ws_url": endpoint.get("ws_url", ""),
                "token_set": bool(endpoint.get("token")),
                "reason": endpoint.get("reason", ""),
            },
            "download_page": DOWNLOAD_PAGE,
            "log": self._tail(15),
            "last_error": self._last_error,
        }

    def password(self) -> str:
        return str(self._cfg("webui_password", "") or "")

    async def reset_password(self) -> Dict[str, Any]:
        """Only for a copy the plugin itself started; deletes webui.json and restarts."""
        info = self.detect()
        if not info.get("installed"):
            return {"ok": False, "message": info.get("reason", "没有找到 SnowLuma")}
        if await self.running() and not (self._proc is not None and self._proc.poll() is None):
            return {"ok": False, "message": "SnowLuma 是手动启动的，请先关掉它，再点一次重置"}
        if self._proc is not None and self._proc.poll() is None:
            await self.stop()
        target = Path(info["dir"]) / "config" / "webui.json"
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            return {"ok": False, "message": f"删不掉 {target}：{exc}"}
        await self._save_cfg({"webui_password": ""})
        result = await self.start()
        return {
            "ok": bool(result.get("ok")),
            "message": "控制台密码已重置" if result.get("ok") else result.get("message", "重置失败"),
            "password": self.password(),
        }

    def open_webui(self) -> Dict[str, Any]:
        try:
            if sys.platform == "win32":
                os.startfile(self.webui_url())  # noqa: S606 - local UI
            else:
                webbrowser.open(self.webui_url())
            return {"ok": True, "url": self.webui_url()}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": f"打不开浏览器：{exc}"}

    def open_folder(self) -> Dict[str, Any]:
        info = self.detect()
        if not info.get("installed"):
            return {"ok": False, "message": info.get("reason", "没有找到 SnowLuma")}
        try:
            if sys.platform == "win32":
                os.startfile(info["dir"])  # noqa: S606 - local folder
            else:
                webbrowser.open(Path(info["dir"]).as_uri())
            return {"ok": True, "dir": info["dir"]}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": f"打不开目录：{exc}"}
