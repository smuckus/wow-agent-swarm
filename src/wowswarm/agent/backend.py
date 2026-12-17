"""OpenAI-compatible chat completion client for a self-hosted model server."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

from wowswarm.config import load_env


class InferenceError(Exception):
    """The configured server is reachable but cannot satisfy the request."""


class InferenceUnavailable(InferenceError):
    """A temporary outage that should pause the agent without losing memory."""


@dataclass(frozen=True)
class InferenceSettings:
    base_url: str = "http://127.0.0.1:11434/v1"
    model: str = "qwen2.5-coder:14b"
    api_key: str = ""
    timeout: float = 180.0
    temperature: float = 0.2
    max_tokens: int = 2048
    json_mode: bool = True
    map_image: bool = False
    reasoning_effort: str | None = None

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> InferenceSettings:
        env = load_env() if env is None else env
        return cls(
            base_url=env.get("WOWSWARM_INFERENCE_URL", cls.base_url).rstrip("/"),
            model=env.get("WOWSWARM_MODEL", cls.model),
            api_key=env.get("WOWSWARM_INFERENCE_API_KEY", ""),
            timeout=float(env.get("WOWSWARM_INFERENCE_TIMEOUT", cls.timeout)),
            temperature=float(env.get("WOWSWARM_MODEL_TEMPERATURE", cls.temperature)),
            max_tokens=int(env.get("WOWSWARM_MODEL_MAX_TOKENS", cls.max_tokens)),
            json_mode=env.get("WOWSWARM_MODEL_JSON_MODE", "1").strip().lower()
            not in ("0", "false", "no", "off"),
            map_image=env.get("WOWSWARM_MODEL_MAP_IMAGE", "").strip().lower()
            in ("1", "true", "yes", "on"),
            reasoning_effort=env.get("WOWSWARM_MODEL_REASONING_EFFORT", cls.reasoning_effort or "")
            or None,
        )


@dataclass(frozen=True)
class ModelReply:
    content: str
    model: str | None = None
    usage: dict = field(default_factory=dict)
    finish_reason: str | None = None


class ModelBackend(Protocol):
    async def complete(self, messages: list[dict]) -> ModelReply: ...


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
        return "".join(parts)
    raise InferenceError("the model response has no text content")


class OpenAICompatibleBackend:
    """One logical model over `/chat/completions`, with no provider-specific types."""

    def __init__(self, settings: InferenceSettings) -> None:
        self.settings = settings
        if not settings.base_url.startswith(("http://", "https://")):
            raise ValueError("inference URL must use http or https")
        if not settings.model:
            raise ValueError("an inference model name is required")
        if settings.timeout <= 0 or settings.max_tokens <= 0:
            raise ValueError("inference timeout and token limit must be positive")

    @property
    def map_image(self) -> bool:
        return self.settings.map_image

    def _request(self, messages: list[dict]) -> ModelReply:
        body = {
            "model": self.settings.model,
            "messages": messages,
            "temperature": self.settings.temperature,
            "max_tokens": self.settings.max_tokens,
            "stream": False,
        }
        if self.settings.reasoning_effort:
            body["reasoning_effort"] = self.settings.reasoning_effort
        if self.settings.json_mode:
            body["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if self.settings.api_key:
            headers["Authorization"] = f"Bearer {self.settings.api_key}"
        request = urllib.request.Request(
            f"{self.settings.base_url}/chat/completions",
            data=json.dumps(body).encode(),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.settings.timeout) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read(1000).decode(errors="replace").strip()
            message = f"inference server returned HTTP {exc.code}"
            if detail:
                message += f": {detail}"
            if exc.code in (408, 429) or exc.code >= 500:
                raise InferenceUnavailable(message) from exc
            raise InferenceError(message) from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise InferenceUnavailable(f"cannot reach the inference server: {exc}") from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise InferenceError(f"the inference server returned invalid JSON: {exc}") from exc

        try:
            choice = payload["choices"][0]
            content = _content_text(choice["message"]["content"])
        except (KeyError, IndexError, TypeError) as exc:
            raise InferenceError("the inference response has no message content") from exc
        return ModelReply(
            content=content,
            model=payload.get("model"),
            usage=payload.get("usage") if isinstance(payload.get("usage"), dict) else {},
            finish_reason=(
                choice.get("finish_reason")
                if isinstance(choice.get("finish_reason"), str)
                else None
            ),
        )

    async def complete(self, messages: list[dict]) -> ModelReply:
        return await asyncio.to_thread(self._request, messages)
