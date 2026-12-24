import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from wowswarm.inference import (
    InferenceError,
    InferenceSettings,
    InferenceStreamBackend,
    InferenceUnavailable,
    ModelReply,
    OpenAICompatibleBackend,
)


class Handler(BaseHTTPRequestHandler):
    requests = []
    status = 200
    response = {}

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        self.__class__.requests.append(
            {"path": self.path, "body": body, "authorization": self.headers.get("Authorization")}
        )
        payload = json.dumps(self.__class__.response).encode()
        self.send_response(self.__class__.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        pass


class StreamHandler(BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        self.__class__.requests.append(body)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        chunks = [
            {"model": "streamed-model", "choices": [{"delta": {"content": '{"action":'}}]},
            {"choices": [{"delta": {"content": '"finish"}'}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 3}},
        ]
        for chunk in chunks:
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def log_message(self, format, *args):
        pass


@pytest.fixture
def inference_server():
    Handler.requests = []
    Handler.status = 200
    Handler.response = {
        "model": "served-model",
        "choices": [{"message": {"content": '{"action":"finish"}'}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 3},
    }
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


@pytest.fixture
def streaming_inference_server():
    StreamHandler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), StreamHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_openai_compatible_backend_posts_messages_and_returns_content(inference_server):
    backend = OpenAICompatibleBackend(
        InferenceSettings(
            base_url=inference_server,
            model="local-player-model",
            api_key="private-token",
            temperature=0.1,
            max_tokens=777,
            reasoning_effort="none",
        )
    )
    reply = asyncio.run(
        backend.complete(
            [
                {"role": "system", "content": "rules"},
                {"role": "user", "content": "state"},
            ]
        )
    )
    assert reply.content == '{"action":"finish"}' and reply.model == "served-model"
    assert reply.usage == {"prompt_tokens": 12, "completion_tokens": 3}
    assert reply.finish_reason == "stop"
    request = Handler.requests[0]
    assert request["path"] == "/v1/chat/completions"
    assert request["authorization"] == "Bearer private-token"
    assert request["body"]["model"] == "local-player-model"
    assert request["body"]["messages"][0] == {"role": "system", "content": "rules"}
    assert request["body"]["max_tokens"] == 777 and request["body"]["stream"] is False
    assert request["body"]["reasoning_effort"] == "none"
    assert request["body"]["response_format"] == {"type": "json_object"}


def test_backend_sends_explicit_response_schema(inference_server):
    schema = {
        "type": "object",
        "properties": {"action": {"const": "finish"}},
        "required": ["action"],
    }
    backend = OpenAICompatibleBackend(
        InferenceSettings(base_url=inference_server), response_schema=schema
    )
    asyncio.run(backend.complete([]))
    assert Handler.requests[0]["body"]["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "planner_decision", "schema": schema},
    }


def test_backend_accepts_text_parts_and_classifies_http_failures(inference_server):
    Handler.response["choices"][0]["message"]["content"] = [
        {"type": "text", "text": "part one "},
        {"type": "text", "text": "part two"},
    ]
    settings = InferenceSettings(base_url=inference_server, model="local")
    backend = OpenAICompatibleBackend(settings)
    assert asyncio.run(backend.complete([])).content == "part one part two"

    Handler.status = 503
    with pytest.raises(InferenceUnavailable, match="HTTP 503"):
        asyncio.run(backend.complete([]))
    Handler.status = 400
    with pytest.raises(InferenceError, match="HTTP 400") as caught:
        asyncio.run(backend.complete([]))
    assert not isinstance(caught.value, InferenceUnavailable)


def test_per_call_output_budget_respects_backend_cap(inference_server):
    backend = OpenAICompatibleBackend(
        InferenceSettings(base_url=inference_server, model="local", max_tokens=500)
    )
    asyncio.run(backend.complete([], max_tokens=350))
    asyncio.run(backend.complete([], max_tokens=700))
    assert [request["body"]["max_tokens"] for request in Handler.requests] == [350, 500]


def test_inference_settings_are_environment_swappable():
    settings = InferenceSettings.from_env(
        {
            "WOWSWARM_INFERENCE_URL": "http://gpu-box:9000/v1/",
            "WOWSWARM_MODEL": "another-open-model",
            "WOWSWARM_INFERENCE_API_KEY": "secret",
            "WOWSWARM_INFERENCE_TIMEOUT": "42",
            "WOWSWARM_MODEL_TEMPERATURE": "0.3",
            "WOWSWARM_MODEL_MAX_TOKENS": "2048",
            "WOWSWARM_MODEL_JSON_MODE": "false",
            "WOWSWARM_MODEL_REASONING_EFFORT": "low",
        }
    )
    assert settings.base_url == "http://gpu-box:9000/v1"
    assert settings.model == "another-open-model" and settings.api_key == "secret"
    assert settings.timeout == 42 and settings.temperature == 0.3
    assert settings.max_tokens == 2048
    assert settings.json_mode is False
    assert settings.reasoning_effort == "low"


def test_streaming_backend_emits_accumulated_sse_content(streaming_inference_server):
    backend = OpenAICompatibleBackend(
        InferenceSettings(base_url=streaming_inference_server, model="local-model")
    )
    chunks = []

    reply = asyncio.run(backend.complete_stream([], chunks.append))

    assert chunks == ['{"action":', '{"action":"finish"}']
    assert reply.content == '{"action":"finish"}'
    assert reply.model == "streamed-model"
    assert reply.usage == {"prompt_tokens": 12, "completion_tokens": 3}
    assert reply.finish_reason == "stop"
    assert StreamHandler.requests[0]["stream"] is True


def test_request_deadline_closes_a_stalled_http_connection():
    async def scenario():
        disconnected = asyncio.Event()

        async def stall(reader, writer):
            try:
                headers = await reader.readuntil(b"\r\n\r\n")
                length = int(
                    next(
                        line.split(b": ", 1)[1]
                        for line in headers.lower().splitlines()
                        if line.startswith(b"content-length:")
                    )
                )
                await reader.readexactly(length)
                if await reader.read(1) == b"":
                    disconnected.set()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(stall, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            backend = OpenAICompatibleBackend(
                InferenceSettings(
                    base_url=f"http://127.0.0.1:{port}/v1",
                    timeout=0.5,
                )
            )
            with pytest.raises(InferenceUnavailable, match="deadline"):
                await backend.complete([])
            await asyncio.wait_for(disconnected.wait(), 1)

    asyncio.run(scenario())


def test_inference_stream_backend_publishes_active_and_recent_generations():
    updates = []

    class StreamingBackend:
        settings = SimpleNamespace(model="local-model")

        async def complete_stream(self, messages, on_delta):
            on_delta('{"action":')
            await asyncio.sleep(0.01)
            assert updates[-1]["active"]["text"] == '{"action":'
            on_delta('{"action":"finish"}')
            return ModelReply(
                '{"action":"finish"}',
                model="served-model",
                usage={"prompt_tokens": 40, "completion_tokens": 8},
                finish_reason="stop",
            )

    backend = InferenceStreamBackend(StreamingBackend(), kind="planner", on_update=updates.append)

    reply = asyncio.run(backend.complete([{"role": "user", "content": "plan context"}]))

    assert reply.content == '{"action":"finish"}'
    state = backend.snapshot()
    assert state["active"] is None
    assert updates[0]["active"]["status"] == "streaming"
    assert updates[0]["active"]["input"] == "plan context"
    assert updates[-1] == state
    assert state["recent"] == [
        {
            "id": 1,
            "kind": "planner",
            "model": "served-model",
            "status": "completed",
            "input": "plan context",
            "text": '{"action":"finish"}',
            "duration_seconds": state["recent"][0]["duration_seconds"],
            "prompt_tokens": 40,
            "completion_tokens": 8,
            "finish_reason": "stop",
            "error": "",
            "started_at": state["recent"][0]["started_at"],
            "updated_at": state["recent"][0]["updated_at"],
        }
    ]


def test_inference_stream_backend_records_stream_errors():
    updates = []

    class BrokenBackend:
        async def complete_stream(self, messages, on_delta):
            on_delta("partial")
            raise InferenceUnavailable("server offline")

    backend = InferenceStreamBackend(BrokenBackend(), on_update=updates.append)

    with pytest.raises(InferenceUnavailable, match="server offline"):
        asyncio.run(backend.complete([]))

    state = backend.snapshot()
    assert state["active"] is None
    recent = state["recent"][0]
    assert recent["status"] == "error"
    assert recent["error"] == "InferenceUnavailable: server offline"
    assert updates[-1] == state


def test_inference_stream_observer_failure_does_not_break_generation():
    class Backend:
        async def complete(self, messages):
            return ModelReply("ok", model="local")

    def broken_observer(_state):
        raise OSError("dashboard offline")

    backend = InferenceStreamBackend(Backend(), on_update=broken_observer)

    assert asyncio.run(backend.complete([])).content == "ok"
    assert backend.snapshot()["recent"][0]["status"] == "completed"
