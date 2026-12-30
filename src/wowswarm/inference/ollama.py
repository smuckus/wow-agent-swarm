"""Ollama chat timing for local background models."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable

import httpx

from . import broker_client
from .backend import InferenceError, InferenceUnavailable, ModelReply, OpenAICompatibleBackend

# Switching context sizes between consecutive calls forces an Ollama runner reload.
FLEET_CONTEXT = 32768


class TimedOllamaBackend(OpenAICompatibleBackend):
    """Stream native chat to measure partial requests and server-side generation."""

    def __init__(
        self, settings, *, response_schema, record: Callable[..., None], context_length=None
    ):
        super().__init__(settings, response_schema=response_schema)
        self.record = record
        self.context_length = context_length
        self.url = f"{settings.base_url.rstrip('/').removesuffix('/v1')}/api/chat"

    async def complete(self, messages: list[dict], *, max_tokens: int | None = None) -> ModelReply:
        body = self._request_body(messages, stream=True, max_tokens=max_tokens)
        native = {
            "model": body["model"],
            "messages": messages,
            "stream": True,
            "options": {"temperature": body["temperature"], "num_predict": body["max_tokens"]},
        }
        if self.context_length:
            native["options"]["num_ctx"] = self.context_length
        if response_format := body.get("response_format"):
            native["format"] = response_format.get("json_schema", {}).get("schema", "json")
        if effort := self.settings.reasoning_effort:
            native["think"] = False if effort == "none" else effort

        started = time.monotonic()
        first_token = None
        final = None
        parts = []
        status = "failed"
        try:
            async with (
                asyncio.timeout(self.settings.timeout),
                httpx.AsyncClient(
                    follow_redirects=True, transport=broker_client.transport.get()
                ) as client,
                client.stream(
                    "POST", self.url, headers=self._headers(), json=native, timeout=None
                ) as response,
            ):
                await self._check_status(response)
                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    chunk = json.loads(line)
                    if error := chunk.get("error"):
                        raise InferenceError(f"Ollama stream error: {error}")
                    message = chunk.get("message") or {}
                    if message.get("thinking") or message.get("content"):
                        if first_token is None:
                            first_token = time.monotonic() - started
                        if content := message.get("content"):
                            parts.append(content)
                    if chunk.get("done"):
                        final = chunk
                        break
            if final is None:
                raise InferenceError("Ollama stream ended before its final timing record")
            status = "completed"
            return ModelReply(
                "".join(parts), model=final.get("model"), finish_reason=final.get("done_reason")
            )
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except (httpx.RequestError, TimeoutError) as exc:
            status = "timeout" if isinstance(exc, TimeoutError) else "failed"
            raise InferenceUnavailable(f"cannot reach Ollama: {exc or status}") from exc
        except (ValueError, AttributeError, TypeError) as exc:
            raise InferenceError(f"Ollama returned an invalid chat stream: {exc}") from exc
        finally:
            elapsed = time.monotonic() - started
            server = final or {}
            seconds = {
                key.removesuffix("_duration") + "_seconds": server[key] / 1e9
                for key in (
                    "total_duration",
                    "load_duration",
                    "prompt_eval_duration",
                    "eval_duration",
                )
                if isinstance(server.get(key), (int, float))
            }
            self.record(
                "authoring_timing",
                model=self.settings.model,
                status=status,
                request_seconds=elapsed,
                time_to_first_token_seconds=first_token,
                seconds_after_first_token=(
                    elapsed - first_token if first_token is not None else None
                ),
                prompt_tokens=server.get("prompt_eval_count"),
                generated_tokens=server.get("eval_count"),
                **seconds,
            )
