"""Model routing and provider calls.

The user asked for a global default model, separate private/group defaults and
per-conversation overrides, which a fixed host binding cannot express.  Providers
are therefore user-defined: ``openai`` / ``anthropic`` endpoints are called
directly, and ``host`` providers borrow one of the N.E.K.O. model bindings by
alias (declared in ``plugin.toml`` as ``[plugin.models.<alias>]``).
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
from typing import Any, Dict, List, Optional

import aiohttp

DEFAULT_OPENAI_BASE = "https://api.openai.com/v1"
DEFAULT_ANTHROPIC_BASE = "https://api.anthropic.com"


class LLMError(RuntimeError):
    pass


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_provider(raw: Dict[str, Any]) -> Dict[str, Any]:
    provider = dict(raw or {})
    kind = str(provider.get("type") or "openai").strip().lower()
    if kind in ("claude", "anthropic_messages"):
        kind = "anthropic"
    if kind in ("neko", "neko_host", "gateway"):
        kind = "host"
    if kind not in ("openai", "anthropic", "host"):
        kind = "openai"
    provider["type"] = kind
    provider.setdefault("id", "")
    provider.setdefault("name", provider.get("id") or "未命名")
    provider.setdefault("base_url", DEFAULT_ANTHROPIC_BASE if kind == "anthropic" else DEFAULT_OPENAI_BASE)
    provider.setdefault("api_key", "")
    provider.setdefault("model", "")
    provider.setdefault("temperature", 0.8)
    provider.setdefault("max_tokens", 800)
    provider.setdefault("timeout", 120)
    provider.setdefault("vision", kind != "host")
    return provider


def openai_endpoint(base_url: str) -> str:
    base = (base_url or DEFAULT_OPENAI_BASE).strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    if re.search(r"/v\d+$", base):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def anthropic_endpoint(base_url: str) -> str:
    base = (base_url or DEFAULT_ANTHROPIC_BASE).strip().rstrip("/")
    if base.endswith("/messages"):
        return base
    if re.search(r"/v\d+$", base):
        return base + "/messages"
    return base + "/v1/messages"


class LLMHub:
    def __init__(self, plugin):
        self.plugin = plugin
        self._session: Optional[aiohttp.ClientSession] = None
        self._host_client = None

    # -- provider registry -------------------------------------------------
    def providers(self) -> List[Dict[str, Any]]:
        raw = self.plugin.cfg.get("models.providers", []) or []
        out = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            provider = normalize_provider(item)
            if not provider.get("id"):
                continue
            out.append(provider)
        # The host model gateway is always available as the first option.  The
        # synthetic provider is never persisted; ``model`` is the declared
        # plugin usage alias resolved by N.E.K.O. itself.
        if not any(item.get("id") == "neko" for item in out):
            out.insert(0, {
                "id": "neko",
                "name": "NEKO 内置模型",
                "type": "host",
                "base_url": "",
                "api_key": "",
                "model": "chat",
                "temperature": 0.8,
                "max_tokens": 800,
                "timeout": 120,
                "vision": True,
                "enabled": True,
                "builtin": True,
            })
        return out

    def provider(self, provider_id: str) -> Optional[Dict[str, Any]]:
        for provider in self.providers():
            if provider["id"] == provider_id:
                return provider
        return None

    def global_provider(self) -> Optional[Dict[str, Any]]:
        explicit = str(self.plugin.cfg.get("models.global", "") or "")
        if explicit:
            found = self.provider(explicit)
            if found:
                return found
        providers = self.providers()
        enabled = [p for p in providers if p.get("enabled", True) is not False]
        return (enabled or providers or [None])[0]

    def resolve(self, chat_type: str, chat_id: Any) -> Optional[Dict[str, Any]]:
        """Per-chat override > private/group default > global default."""
        models = self.plugin.cfg.section("models")
        overrides = models.get("private_overrides" if chat_type == "private" else "group_overrides") or {}
        chosen = ""
        if isinstance(overrides, dict):
            chosen = str(overrides.get(str(chat_id), "") or "")
        if not chosen:
            chosen = str(models.get("private_default" if chat_type == "private" else "group_default", "") or "")
        if chosen:
            found = self.provider(chosen)
            if found:
                return found
        return self.global_provider()

    def routing_table(self) -> Dict[str, Any]:
        return {
            "global": (self.global_provider() or {}).get("id", ""),
            "private_default": self.plugin.cfg.get("models.private_default", ""),
            "group_default": self.plugin.cfg.get("models.group_default", ""),
            "private_overrides": self.plugin.cfg.get("models.private_overrides", {}) or {},
            "group_overrides": self.plugin.cfg.get("models.group_overrides", {}) or {},
        }

    # -- low level ---------------------------------------------------------
    async def _http(self, method: str, url: str, **kwargs) -> aiohttp.ClientResponse:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return await self._session.request(method, url, **kwargs)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _host_client_get(self):
        if self._host_client is not None:
            return self._host_client
        models = getattr(self.plugin.ctx, "models", None)
        if models is None or not hasattr(models, "get_client"):
            raise LLMError("当前 N.E.K.O. 版本不支持宿主模型网关")
        client = models.get_client()
        if inspect.isawaitable(client):
            client = await client
        self._host_client = client
        return client

    # -- public ------------------------------------------------------------
    async def complete(
        self,
        provider: Optional[Dict[str, Any]],
        system: str,
        messages: List[Dict[str, str]],
        *,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        purpose: str = "chat",
    ) -> str:
        if not provider:
            raise LLMError("还没有配置任何模型，请到设置页的“模型”里添加")
        kind = provider.get("type", "openai")
        model = str(provider.get("model") or "")
        tokens = max_tokens or _as_int(provider.get("max_tokens"), 800)
        temp = _as_float(temperature if temperature is not None else provider.get("temperature"), 0.8)
        timeout = aiohttp.ClientTimeout(total=_as_float(provider.get("timeout"), 120))

        if kind == "host":
            return await self._complete_host(provider, system, messages, tokens, temp)

        if kind == "anthropic":
            payload = {
                "model": model,
                "max_tokens": tokens,
                "temperature": temp,
                "system": system or "",
                "messages": self._anthropic_messages(messages),
            }
            headers = {
                "content-type": "application/json",
                "x-api-key": provider.get("api_key", ""),
                "anthropic-version": "2023-06-01",
                "anthropic-beta": "messages-2023-12-15",
            }
            url = anthropic_endpoint(provider.get("base_url", ""))
            return await self._post_json(url, headers, payload, timeout, purpose, anthropic=True)

        payload = {
            "model": model,
            "messages": ([{"role": "system", "content": system}] if system else []) + messages,
            "temperature": temp,
            "max_tokens": tokens,
            "stream": False,
        }
        headers = {
            "content-type": "application/json",
            "authorization": "Bearer " + str(provider.get("api_key") or ""),
        }
        url = openai_endpoint(provider.get("base_url", ""))
        return await self._post_json(url, headers, payload, timeout, purpose)

    @staticmethod
    def _anthropic_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for message in messages:
            role = message.get("role")
            if role not in ("user", "assistant"):
                continue
            content = message.get("content")
            if not isinstance(content, list):
                out.append({"role": role, "content": content or ""})
                continue
            blocks: List[Dict[str, Any]] = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    blocks.append({"type": "text", "text": str(part.get("text") or "")})
                elif part.get("type") == "image_url":
                    url = str((part.get("image_url") or {}).get("url") or "")
                    if url.startswith("data:") and "," in url:
                        header, b64 = url.split(",", 1)
                        media = header[5:].split(";")[0] or "image/jpeg"
                        blocks.append(
                            {
                                "type": "image",
                                "source": {"type": "base64", "media_type": media, "data": b64},
                            }
                        )
                    elif url:
                        blocks.append({"type": "text", "text": f"[图片] {url}"})
            out.append({"role": role, "content": blocks or [{"type": "text", "text": ""}]})
        return out

    async def _post_json(self, url: str, headers: Dict[str, str], payload: Dict[str, Any], timeout, purpose: str, anthropic: bool = False) -> str:
        attempt_payload = dict(payload)
        last_error = ""
        for attempt in range(3):
            try:
                async with await self._http("POST", url, headers=headers, json=attempt_payload, timeout=timeout) as resp:
                    body = await resp.text()
                    if resp.status >= 400:
                        last_error = f"HTTP {resp.status}: {body[:400]}"
                        if attempt == 0 and ("temperature" in body or "max_tokens" in body or "max_completion_tokens" in body):
                            attempt_payload.pop("temperature", None)
                            if "max_completion_tokens" in body:
                                attempt_payload["max_completion_tokens"] = attempt_payload.pop("max_tokens", 800)
                            continue
                        if resp.status in (429, 500, 502, 503, 504):
                            await asyncio.sleep(1.5 * (attempt + 1))
                            continue
                        raise LLMError(last_error)
                    data = json.loads(body)
            except LLMError:
                raise
            except asyncio.TimeoutError as exc:
                raise LLMError("模型请求超时") from exc
            except aiohttp.ClientError as exc:
                last_error = f"网络错误: {exc}"
                await asyncio.sleep(1.0 + attempt)
                continue
            except json.JSONDecodeError as exc:
                raise LLMError(f"模型返回了无法解析的内容: {body[:200]}") from exc
            return self._extract_text(data, anthropic)
        raise LLMError(last_error or "模型请求失败")

    @staticmethod
    def _extract_text(data: Dict[str, Any], anthropic: bool = False) -> str:
        if anthropic:
            blocks = data.get("content") or []
            texts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
            return "".join(texts).strip()
        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"模型返回为空: {str(data)[:300]}")
        message = choices[0].get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            return "".join(str(part.get("text", "")) for part in content if isinstance(part, dict)).strip()
        return str(content or "").strip()

    async def _complete_host(self, provider, system: str, messages: List[Dict[str, str]], tokens: int, temp: float) -> str:
        client = await self._host_client_get()
        alias = str(provider.get("model") or "chat")
        payload_messages = ([{"role": "system", "content": system}] if system else []) + messages
        last_error = ""
        for attempt in range(2):
            try:
                response = client.chat.completions.create(
                    model=alias,
                    messages=payload_messages,
                    max_tokens=tokens,
                    temperature=temp,
                )
                if inspect.isawaitable(response):
                    response = await response
                content = response.choices[0].message.content
                return (content or "").strip()
            except Exception as exc:  # noqa: BLE001 - SDK raises many provider specific types
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt == 0:
                    try:
                        response = client.chat.completions.create(model=alias, messages=payload_messages, max_tokens=tokens)
                        if inspect.isawaitable(response):
                            response = await response
                        return (response.choices[0].message.content or "").strip()
                    except Exception as exc2:  # noqa: BLE001
                        last_error = f"{type(exc2).__name__}: {exc2}"
                        break
        raise LLMError(f"宿主模型调用失败（{last_error}）")

    # -- convenience -------------------------------------------------------
    async def ask(
        self,
        system: str,
        user: str,
        *,
        provider: Optional[Dict[str, Any]] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        purpose: str = "task",
    ) -> str:
        return await self.complete(
            provider or self.global_provider(),
            system,
            [{"role": "user", "content": user}],
            max_tokens=max_tokens,
            temperature=temperature,
            purpose=purpose,
        )

    async def test(self, provider_id: str = "") -> Dict[str, Any]:
        provider = self.provider(provider_id) if provider_id else self.global_provider()
        if not provider:
            return {"ok": False, "error": "没有可用的模型"}
        started = asyncio.get_event_loop().time()
        text = await self.complete(
            provider,
            "你是连通性测试助手。",
            [{"role": "user", "content": "只回复两个字：收到"}],
            max_tokens=20,
            temperature=0,
        )
        elapsed = round(asyncio.get_event_loop().time() - started, 2)
        return {"ok": True, "provider": provider.get("id"), "model": provider.get("model"), "reply": text, "elapsed": elapsed}
