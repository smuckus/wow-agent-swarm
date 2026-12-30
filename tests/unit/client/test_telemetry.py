import asyncio
import contextlib
import json
from types import SimpleNamespace

from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.client.telemetry import publish, report_loop, snapshot
from wowswarm.config import ServerSettings
from wowswarm.dashboard.server import Dashboard


def set_guid(fields, field, guid):
    fields[field] = guid & 0xFFFFFFFF
    fields[field + 1] = guid >> 32


def reporting_client():
    client = HeadlessClient(
        ServerSettings(navigation_url=None), "SECRET_ACCOUNT", "SECRET_PASSWORD"
    )
    enum = lambda name: SimpleNamespace(name=name)  # noqa: E731
    client.character = SimpleNamespace(
        name="Observer",
        race=enum("HUMAN"),
        class_type=enum("WARRIOR"),
        gender=enum("FEMALE"),
        level=1,
    )
    client.guid = 42
    client.map_id = 0
    client.position = Position(1, 2, 3, 0.25)
    base = F.PLAYER_QUEST_LOG_1_1
    client.objects.objects[42] = WorldObject(
        42,
        "player",
        {
            F.UNIT_HEALTH: 50,
            F.UNIT_MAXHEALTH: 100,
            F.UNIT_LEVEL: 3,
            F.PLAYER_XP: 200,
            F.PLAYER_NEXT_LEVEL_XP: 900,
            base: 7,
            base + 1: 2 | (3 << 6) | (1 << 24),
            base + 2: 12345,
            base + 57: 8,
            base + 58: (2 << 24),
        },
    )
    return client


def test_overlay_balance_and_average_durability_ignore_backpack_and_nonwearing_gear():
    client = reporting_client()
    assert snapshot(client)["stats"]["money"] == 0
    assert "equipment_durability_pct" not in snapshot(client)["stats"]
    client.me.fields[F.PLAYER_FIELD_COINAGE] = 12345
    for slot, current, maximum in [(0, 5, 10), (1, 0, 0), (2, 0, 60), (24, 10, 10)]:
        guid = 0x4000000000000010 + slot
        set_guid(client.me.fields, int(F.PLAYER_FIELD_INV_HEAD) + slot * 2, guid)
        client.objects.objects[guid] = WorldObject(
            guid,
            "item",
            {F.OBJECT_ENTRY: 25, F.ITEM_DURABILITY: current, F.ITEM_MAXDURABILITY: maximum},
        )
    stats = snapshot(client)["stats"]
    assert stats["money"] == 12345
    assert stats["equipment_durability_pct"] == 25


def test_snapshot_uses_current_player_fields_without_secrets_or_nearby_objects():
    client = reporting_client()
    client.objects.objects[99] = WorldObject(99, "player", name="SomeoneElse")
    client.quests = {7: {"title": "Learned quest title"}}
    client.agent_status = {
        "goal": "Observe the valley",
        "turn": 2,
        "phase": "thinking",
        "updated_at": 1.0,
        "strategy": {"intent": "Look around", "plan": [], "expectation": "See a creature"},
        "decision": None,
        "last_report": None,
        "messages": [],
    }
    data = snapshot(client)
    assert data["level"] == 3
    assert data["position"] == {"x": 1, "y": 2, "z": 3, "o": 0.25}
    assert data["stats"]["health"] == 50
    assert data["quests"][0] == {
        "quest_id": 7,
        "slot": 0,
        "counts": [2, 3, 0, 0],
        "complete": True,
        "failed": False,
        "timer": 12345,
        "title": "Learned quest title",
    }
    assert data["quests"][1]["slot"] == 19
    assert data["quests"][1]["failed"]
    client.inference_stream = {"active": None, "recent": []}
    data = snapshot(client)
    assert "agent" not in data and "inference" not in data
    assert "SECRET" not in str(data) and "SomeoneElse" not in str(data)
    client.objects.clear()
    assert snapshot(client)["quests"] == []
    assert data["inventory"]["bags"][0] == {
        "name": "Backpack",
        "bag_entry": 0,
        "slots": [None] * 16,
    }


def test_snapshot_reports_observed_bag_layout_and_item_metadata():
    client = reporting_client()
    me = client.objects.get(42)
    item_guid = 0x4000000000000010
    set_guid(me.fields, int(F.PLAYER_FIELD_INV_HEAD) + 24 * 2, item_guid)
    client.objects.objects[item_guid] = WorldObject(
        item_guid, "item", {F.OBJECT_ENTRY: 117, F.ITEM_STACK_COUNT: 3}
    )
    client._item_info[117] = {
        "name": "Tough Jerky",
        "quality": "normal",
        "category": "Consumable",
        "subtype": "Cheese Or Bread",
        "display_id": 9002,
        "item_level": 5,
        "required_level": 1,
        "container_slots": 0,
    }

    inventory = snapshot(client)["inventory"]

    assert inventory["bags"][0]["slots"] == [None, {"entry": 117, "count": 3}] + [None] * 14
    assert inventory["items"]["117"]["name"] == "Tough Jerky"
    assert inventory["items"]["117"]["display_id"] == 9002


def test_snapshot_includes_received_quest_objectives_and_target_labels():
    client = reporting_client()
    client.quests[7] = {
        "title": "Kobold Camp Cleanup",
        "objective_text": "Kill 10 Kobold Vermin, then return to Marshal McBride.",
        "objective_texts": ["", "", "", ""],
        "objectives": [
            {
                "creature_id": 6,
                "kill_count": 10,
                "required_item_id": 0,
                "required_item_count": 0,
            },
            {"creature_id": 0, "kill_count": 0, "required_item_id": 0, "required_item_count": 0},
            {"creature_id": 0, "kill_count": 0, "required_item_id": 0, "required_item_count": 0},
            {"creature_id": 0, "kill_count": 0, "required_item_id": 0, "required_item_count": 0},
        ],
    }
    client._creature_names[6] = "Kobold Vermin"

    quest = snapshot(client)["quests"][0]

    assert quest["title"] == "Kobold Camp Cleanup"
    assert quest["objective_text"] == "Kill 10 Kobold Vermin, then return to Marshal McBride."
    assert quest["objectives"][0] == {
        "creature_id": 6,
        "kill_count": 10,
        "required_item_id": 0,
        "required_item_count": 0,
        "label": "Kobold Vermin",
    }
    assert "objective_lines" not in quest


def test_snapshot_derives_item_quest_progress_from_observed_inventory():
    client = reporting_client()
    me = client.objects.get(42)
    base = F.PLAYER_QUEST_LOG_1_1
    me.fields[base + 3] = 179
    me.fields[base + 4] = 0
    me.fields[base + 5] = 0
    client.quests[179] = {
        "title": "Dwarven Outfitters",
        "objective_text": "Sten Stoutarm would like 8 pieces of Tough Wolf Meat.",
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 750,
                "required_item_count": 8,
            }
        ],
    }
    client._item_info[750] = {"name": "Tough Wolf Meat"}
    item_guid = 0x4000000000000010
    set_guid(me.fields, int(F.PLAYER_FIELD_INV_HEAD), item_guid)
    client.objects.objects[item_guid] = WorldObject(
        item_guid,
        "item",
        {F.OBJECT_ENTRY: 750, F.ITEM_STACK_COUNT: 5},
    )

    quest = next(q for q in snapshot(client)["quests"] if q["quest_id"] == 179)
    assert quest["counts"] == [5, 0, 0, 0]
    assert quest["complete"] is False
    assert quest["objectives"][0]["label"] == "Tough Wolf Meat"

    client.objects.objects[item_guid].fields[F.ITEM_STACK_COUNT] = 8
    quest = next(q for q in snapshot(client)["quests"] if q["quest_id"] == 179)
    assert quest["counts"] == [8, 0, 0, 0]
    assert quest["complete"] is True


def test_publish_compacts_oversized_inventory_metadata_within_the_32_kib_bound():
    async def scenario():
        captured = []

        async def capture(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            captured.append(await reader.readexactly(length))
            writer.write(b"HTTP/1.1 204 No Content\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(capture, "127.0.0.1", 0)
        async with server:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            report = snapshot(reporting_client())
            report["inventory"] = {
                "items": {
                    str(entry): {
                        "name": "N" * 64,
                        "quality": "rare",
                        "category": "C" * 24,
                        "subtype": "S" * 40,
                        "display_id": entry,
                        "item_level": 60,
                        "required_level": 60,
                    }
                    for entry in range(1, 161)
                },
                "equipment": [None] * 19,
                "bags": [{"name": "Backpack", "bag_entry": 0, "slots": [None] * 16}],
            }
            assert len(json.dumps(report, separators=(",", ":")).encode()) > 32768

            await publish(url, report)

        body = captured[0]
        assert len(body) <= 32768
        inventory = json.loads(body)["inventory"]
        assert inventory["items"]["1"] == {
            "name": "N" * 32,
            "quality": "rare",
            "category": "C" * 16,
            "subtype": "S" * 24,
            "display_id": 1,
            "item_level": 60,
            "required_level": 60,
        }

    asyncio.run(scenario())


def test_publish_keeps_runtime_journal_and_llm_feed_within_the_32_kib_bound():
    async def scenario():
        captured = []

        async def capture(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            captured.append(await reader.readexactly(length))
            writer.write(b"HTTP/1.1 204 No Content\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        def call(call_id, status, text):
            return {
                "id": call_id,
                "kind": "planner",
                "model": "qwen2.5:14b",
                "status": status,
                "input": "p" * 4000,
                "text": text,
                "duration_seconds": 1.0,
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "finish_reason": "stop",
                "error": "",
                "started_at": 100.0,
                "updated_at": 101.0,
            }

        server = await asyncio.start_server(capture, "127.0.0.1", 0)
        async with server:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            report = snapshot(reporting_client())
            report["journal"] = [
                {"seq": index, "t": float(index), "kind": "chat", "text": "j" * 240}
                for index in range(1, 51)
            ]
            report["llm"] = {
                "active": call(5, "streaming", "a" * 6000),
                "recent": [call(index, "completed", "b" * 3000) for index in range(1, 5)],
            }
            assert len(json.dumps(report, separators=(",", ":")).encode()) > 32768

            await publish(url, report)

        body = json.loads(captured[0])
        assert len(captured[0]) <= 32768
        assert len(body["journal"]) == 20
        assert all(len(event["text"]) <= 120 for event in body["journal"])
        assert 0 < len(body["llm"]["active"]["text"]) <= 6000
        assert 0 < len(body["llm"]["active"]["input"]) <= 1200
        assert 0 < len(body["llm"]["recent"]) <= 4
        assert all(len(call["text"]) <= 3000 for call in body["llm"]["recent"])
        assert all(len(call["input"]) <= 1200 for call in body["llm"]["recent"])

    asyncio.run(scenario())


def test_client_report_reaches_real_http_handler_and_close_cancels_reporting():
    async def scenario():
        app = Dashboard()
        server = await asyncio.start_server(app.handle, "127.0.0.1", 0, limit=8192)
        async with server:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            client = reporting_client()
            task = asyncio.create_task(report_loop(client, url))
            # Publishing is explicit: the client does not start it during login.
            client._tasks.append(task)
            async with asyncio.timeout(2):
                while not app.store.read("42"):
                    await asyncio.sleep(0.01)
            assert app.store.read("42")["quests"][0]["quest_id"] == 7
            assert "agent" not in app.store.read("42")
            assert "inference" not in app.store.read("42")
            await client.close()
            assert task.cancelled() and client.closed.is_set()

    asyncio.run(scenario())


def test_unavailable_dashboard_does_not_stop_report_loop_or_gameplay(monkeypatch):
    attempts = []

    async def fail(url, data):
        attempts.append(data)
        raise OSError("offline")

    monkeypatch.setattr("wowswarm.client.telemetry.publish", fail)

    async def scenario():
        client = reporting_client()
        task = asyncio.create_task(report_loop(client, "http://127.0.0.1:1"))
        try:
            await asyncio.sleep(0.02)
            assert not task.done() and len(attempts) == 1
            client.position.x = 99
            await asyncio.sleep(1.05)
            assert len(attempts) == 2 and attempts[1]["position"]["x"] == 99
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def test_hanging_http_exchange_times_out_and_closes_socket():
    async def scenario():
        closed = asyncio.Event()

        async def hang(reader, writer):
            await reader.read()
            closed.set()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(hang, "127.0.0.1", 0)
        async with server:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            try:
                await publish(url, snapshot(reporting_client()))
            except TimeoutError:
                pass
            else:
                raise AssertionError("publisher should time out")
            await asyncio.wait_for(closed.wait(), 1)

    asyncio.run(scenario())


def test_telemetry_settings_can_be_disabled_or_redirected():
    assert ServerSettings.from_env({"WOWSWARM_DASHBOARD_URL": ""}).dashboard_url is None
    assert (
        ServerSettings.from_env({"WOWSWARM_DASHBOARD_URL": "http://dashboard:8091"}).dashboard_url
        == "http://dashboard:8091"
    )


def test_ready_requires_independent_counters_and_carried_items():
    from wowswarm.client.quests import ready_for_turn_in

    item = dict(required_item_id=18, required_item_count=2)
    status = dict(counts=[0, 0, 0, 0])
    info = dict(objectives=[dict(item, kill_count=1)])
    state = dict(quests={7: info}, quest_log={7: status}, inventory=[dict(entry=18, count=2)])
    assert not ready_for_turn_in(state, 7)
    status["counts"][0] = 1
    assert ready_for_turn_in(state, 7)
    state["inventory"].clear()
    status["counts"][0] = 3
    assert not ready_for_turn_in(state, 7)
    state["inventory"] = [dict(entry=18, count=1)] * 2
    info["objectives"] = [item, dict(gameobject_count=1)]
    assert not ready_for_turn_in(state, 7)
    status["counts"][1] = 1
    assert ready_for_turn_in(state, 7)
    info["source_item_id"] = 18
    assert not ready_for_turn_in(state, 7)
    info["objectives"] = [{}]
    assert not ready_for_turn_in(state, 7)
    status["complete"] = True
    assert ready_for_turn_in(state, 7)
    status["failed"] = True
    assert not ready_for_turn_in(state, 7)
