"""OpenAI-compatible chat completion client for a self-hosted model server."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from collections.abc import Callable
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
    model: str = "qwen2.5:14b"
    api_key: str = ""
    timeout: float = 180.0
    temperature: float = 0.2
    max_tokens: int = 2048
    json_mode: bool = True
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
            reasoning_effort=env.get("WOWSWARM_MODEL_REASONING_EFFORT", cls.reasoning_effort or "")
            or None,
        )


@dataclass(frozen=True)
class ModelReply:
    content: str
    model: str | None = None
    usage: dict = field(default_factory=dict)
    finish_reason: str | None = None
    call_id: int | None = field(default=None, compare=False)


class ModelBackend(Protocol):
    async def complete(
        self, messages: list[dict], *, max_tokens: int | None = None
    ) -> ModelReply: ...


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

    def __init__(
        self,
        settings: InferenceSettings,
        *,
        response_schema: dict | Callable[[], dict] | None = None,
    ) -> None:
        self.settings = settings
        self._response_schema = response_schema
        if not settings.base_url.startswith(("http://", "https://")):
            raise ValueError("inference URL must use http or https")
        if not settings.model:
            raise ValueError("an inference model name is required")
        if settings.timeout <= 0 or settings.max_tokens <= 0:
            raise ValueError("inference timeout and token limit must be positive")

    def _request(self, messages: list[dict], max_tokens: int | None = None) -> ModelReply:
        request = urllib.request.Request(
            f"{self.settings.base_url}/chat/completions",
            data=json.dumps(
                self._request_body(messages, stream=False, max_tokens=max_tokens)
            ).encode(),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.settings.timeout) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            raise self._http_error(exc) from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise InferenceUnavailable(f"cannot reach the inference server: {exc}") from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise InferenceError(f"the inference server returned invalid JSON: {exc}") from exc
        return self._parse_reply(payload)

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.settings.api_key:
            headers["Authorization"] = f"Bearer {self.settings.api_key}"
        return headers

    def _request_body(
        self, messages: list[dict], *, stream: bool, max_tokens: int | None = None
    ) -> dict:
        if max_tokens is not None and max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        body = {
            "model": self.settings.model,
            "messages": messages,
            "temperature": self.settings.temperature,
            "max_tokens": min(max_tokens, self.settings.max_tokens)
            if max_tokens is not None
            else self.settings.max_tokens,
            "stream": stream,
        }
        if self.settings.reasoning_effort:
            body["reasoning_effort"] = self.settings.reasoning_effort
        if self.settings.json_mode:
            schema = (
                self._response_schema()
                if callable(self._response_schema)
                else self._response_schema
            )
            body["response_format"] = (
                {"type": "json_object"}
                if schema is None
                else {
                    "type": "json_schema",
                    "json_schema": {"name": "planner_decision", "schema": schema},
                }
            )
        return body

    @staticmethod
    def _http_error(exc: urllib.error.HTTPError) -> InferenceError:
        detail = exc.read(1000).decode(errors="replace").strip()
        message = f"inference server returned HTTP {exc.code}"
        if detail:
            message += f": {detail}"
        if exc.code in (408, 429) or exc.code >= 500:
            return InferenceUnavailable(message)
        return InferenceError(message)

    @staticmethod
    def _parse_reply(payload: dict) -> ModelReply:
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

    def _request_stream(
        self,
        messages: list[dict],
        on_delta: Callable[[str], None] | None,
        max_tokens: int | None = None,
    ) -> ModelReply:
        request = urllib.request.Request(
            f"{self.settings.base_url}/chat/completions",
            data=json.dumps(
                self._request_body(messages, stream=True, max_tokens=max_tokens)
            ).encode(),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.settings.timeout) as response:
                if response.headers.get_content_type() != "text/event-stream":
                    reply = self._parse_reply(json.load(response))
                    if on_delta is not None and reply.content:
                        on_delta(reply.content)
                    return reply
                parts: list[str] = []
                model = None
                usage: dict = {}
                finish_reason = None
                for raw_line in response:
                    line = raw_line.decode("utf-8").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError as exc:
                        raise InferenceError(
                            f"the inference stream returned invalid JSON: {exc}"
                        ) from exc
                    if not isinstance(chunk, dict):
                        raise InferenceError("the inference stream returned a non-object chunk")
                    error = chunk.get("error")
                    if error:
                        message = error.get("message") if isinstance(error, dict) else str(error)
                        raise InferenceError(f"inference stream error: {message}")
                    if isinstance(chunk.get("model"), str):
                        model = chunk["model"]
                    if isinstance(chunk.get("usage"), dict):
                        usage = chunk["usage"]
                    choices = chunk.get("choices")
                    if not isinstance(choices, list) or not choices:
                        continue
                    choice = choices[0] if isinstance(choices[0], dict) else {}
                    if isinstance(choice.get("finish_reason"), str):
                        finish_reason = choice["finish_reason"]
                    delta = choice.get("delta")
                    if not isinstance(delta, dict) or delta.get("content") is None:
                        continue
                    text = _content_text(delta["content"])
                    if text:
                        parts.append(text)
                        if on_delta is not None:
                            on_delta("".join(parts))
                content = "".join(parts)
                if not parts and finish_reason is None and not usage:
                    raise InferenceError("the inference stream ended without content")
                return ModelReply(
                    content=content,
                    model=model,
                    usage=usage,
                    finish_reason=finish_reason,
                )
        except urllib.error.HTTPError as exc:
            raise self._http_error(exc) from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise InferenceUnavailable(f"cannot reach the inference server: {exc}") from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise InferenceError(f"the inference server returned invalid JSON: {exc}") from exc

    async def complete(self, messages: list[dict], *, max_tokens: int | None = None) -> ModelReply:
        return await asyncio.to_thread(self._request, messages, max_tokens)

    async def complete_stream(
        self,
        messages: list[dict],
        on_delta: Callable[[str], None] | None = None,
        *,
        max_tokens: int | None = None,
    ) -> ModelReply:
        return await asyncio.to_thread(self._request_stream, messages, on_delta, max_tokens)
