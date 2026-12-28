import asyncio
import base64
import io
import json
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from wowswarm.dashboard.server import Dashboard
from wowswarm.evaluation import button_policy
from wowswarm.evaluation.vision_buttons import capture


def test_observer_expires_and_does_not_mix_graphical_players():
    async def scenario():
        dashboard = Dashboard()

        async def request(report=None, origin=False):
            body = json.dumps(report).encode() if report else b""
            method = "POST" if report else "GET"
            headers = f"{method} /api/vision-player HTTP/1.1\r\n"
            headers += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            if origin:
                headers += "Origin: http://localhost\r\n"
            reader = asyncio.StreamReader()
            reader.feed_data((headers + "\r\n").encode() + body)
            return await dashboard.route(reader)

        assert json.loads((await request())[2]) is None
        row = dict(
            name="Test",
            model="vision",
            turn=1,
            phase="sent",
            key="W",
            action="Forward",
            ms=120,
            reason="<explore>",
            observation="Road ahead",
            extra="private",
        )
        assert (await request(row, True))[0] == 403
        for i in range(1, 9):
            assert (await request(dict(row, turn=i)))[0] == 204
        await request(dict(row, phase="reading", turn=9))
        state = json.loads((await request())[2])
        assert state["phase"] == "reading"
        assert [item["turn"] for item in state["history"]] == list(range(8, 2, -1))
        assert "extra" not in state
        await request(dict(row, name="Next", phase="reading"))
        await request(dict(row, phase="offline"))
        assert json.loads((await request())[2])["history"] == []
        dashboard.vision.expires = 0
        assert json.loads((await request())[2]) is None
        with pytest.raises(ValueError):
            await request(dict(row, phase="sent", key="too many keys"))

    asyncio.run(scenario())


def test_private_window_capture_uses_no_keyboard():
    async def scenario():
        reader = asyncio.StreamReader()

        class Writer:
            def write(self, data):
                assert data == b"frame\n"

            async def drain(self):
                pass

        process = SimpleNamespace(stdin=Writer(), stdout=reader)
        data = io.BytesIO()
        Image.new("RGB", (800, 600), "green").save(data, "PNG")
        frame = data.getvalue()
        reader.feed_data(len(frame).to_bytes(4, "little") + frame)
        assert await capture(process) == frame
        reader.feed_data((2_000_001).to_bytes(4, "little"))
        with pytest.raises(ValueError):
            await capture(process)

    asyncio.run(scenario())


def test_frames_span_inputs_and_overlay_only_reports_sent_keys(tmp_path, monkeypatch):
    (tmp_path / "character").write_text("Test")
    monkeypatch.setenv("WOWSWARM_BUTTON_STEPS", "3")
    monkeypatch.setenv("WOWSWARM_BUTTON_FRAMES", "2")
    frames = iter([b"first", b"second", b"third"])
    events = []
    messages = []
    buttons = iter(["forward", "wait", "tab"])

    async def frame(process):
        return next(frames)

    async def send(process, command):
        events.append(command)

    async def sleep(seconds):
        pass

    def reply(request):
        row = json.loads(request.content)
        if request.url.path == "/api/chat":
            messages.append(row["messages"][0])
            choice = dict(
                confirmed_outcomes=f"Result {len(messages)}",
                current_intent=f"Explore {len(messages)}",
                button=next(buttons),
            )
            return httpx.Response(200, json={"message": {"content": json.dumps(choice)}})
        assert request.url.path == "/api/vision-player"
        events.append(row["phase"])
        return httpx.Response(204)

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(reply), **kw)
    )
    monkeypatch.setattr(button_policy, "capture", frame)
    monkeypatch.setattr(button_policy, "send", send)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    asyncio.run(button_policy.trial(None, tmp_path, True))
    assert [[base64.b64decode(f) for f in m["images"]] for m in messages] == [
        [b"first"],
        [b"first", b"second"],
        [b"second", b"third"],
    ]
    assert "Result 1" not in messages[0]["content"]
    assert "Result 1" in messages[1]["content"]
    assert "Explore 1" in messages[1]["content"]
    assert "Result 1" not in messages[2]["content"]
    assert "Result 2" in messages[2]["content"]
    assert "Explore 2" in messages[2]["content"]
    assert messages[-1]["content"].endswith('["forward", "wait"]')
    decisions = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert decisions[2]["current_intent"] == "Explore 3"
    assert events == [
        "reading",
        "button 87 1100",
        "sent",
        "reading",
        "wait",
        "reading",
        "button 9 65",
        "sent",
        "offline",
    ]
    assert button_policy.BUTTONS.keys() == button_policy.LABELS.keys()


@pytest.mark.parametrize(
    ("button", "x", "y", "expected"),
    [
        ("right_click", 500, 500, "mouse right_click 400 300"),
        ("left_click", 1000, 1000, "mouse left_click 799 599"),
        ("hover", 0, 0, "mouse hover 0 0"),
    ],
)
def test_mouse_input_stays_in_window_and_reports_coordinates(button, x, y, expected):
    resolve = button_policy.resolve_input
    command, description, label, action = resolve(dict(button=button, x=x, y=y))
    assert command == expected
    assert description == f"{button}({x},{y})"
    assert label == button_policy.MOUSE[button]
    assert action.endswith(", ".join(command.split()[-2:]))


@pytest.mark.parametrize("bad", [-1, 1001, 0.2, True, "10\nbutton 13 55"])
def test_bad_pointer_input_is_never_dispatched(bad):
    for row in (dict(x=bad, y=0), dict(x=0, y=bad)):
        with pytest.raises(ValueError):
            button_policy.resolve_input(dict(button="left_click", **row))


def test_controls_reflect_client_click_to_move_setting():
    enabled = button_policy.instructions(True)
    manual = button_policy.instructions(False)
    assert "Click-to-move is ON" in enabled
    assert "Walk into talking range first" in manual
    assert "Click-to-move is ON" not in manual
    assert "right_click" in enabled and "right_click" in manual


def test_graphical_player_uses_swarm_goal():
    from wowswarm.evaluation.adventuring import ADVENTURING_GOAL

    for mode in (True, False):
        assert button_policy.instructions(mode).split("\n\n", 1)[0] == ADVENTURING_GOAL


def test_player_can_use_every_advertised_key():
    import re
    from pathlib import Path

    bridge = Path(__file__).parents[1] / "server" / "parity-client.ps1"
    allowed = re.search(r"\$key -notin @\(([\d,]+)\)", bridge.read_text())
    keys = {int(k) for k in allowed.group(1).split(",")}
    prompt = button_policy.instructions(True)
    assert keys == {b[0] for b in button_policy.BUTTONS.values() if b}
    for name, (key, command, label, duration) in button_policy.CONTROLS.items():
        assert name in button_policy.SCHEMA["properties"]["button"]["enum"]
        wire, value, display, action = button_policy.resolve_input({"button": name})
        assert value == name and display == key and action == label
        assert wire.endswith(f" {duration}")
        if command.startswith("ACTIONBUTTON"):
            assert name == key and name in prompt.split(" activate action bar")[0].splitlines()[-1]
        else:
            assert f"{name} [{key}] {label}" in prompt
    assert "Fireball" not in prompt
    assert "OPENCHAT" not in {row[1] for row in button_policy.CONTROLS.values()}
