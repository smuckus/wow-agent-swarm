#!/usr/bin/env python3
"""Exercise the dashboard on an ephemeral local port with synthetic reports.

    uv run --with playwright python scripts/check-dashboard-browser.py

Requires a Playwright Chromium install. No WoW/networked game access and no Node
build step. This checks the real browser modules rather than a copy of their logic.
"""

import asyncio
import io
import json
import struct
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from zipfile import ZipFile

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from wowswarm.dashboard.areas import AreaLookup
from wowswarm.dashboard.live import LiveStream
from wowswarm.dashboard.server import Dashboard


def fixture_data(root):
    strings = b"\0Test Zone\0Test Village\0Neighbor Zone\0"
    rows = []
    areas = [(10, 0, 100, 1), (11, 10, 101, 11), (20, 0, 102, 24)]
    for area_id, parent, flag, offset in areas:
        row = [0] * 25
        row[:4] = area_id, 0, parent, flag
        row[11] = offset
        rows.append(struct.pack("<25I", *row))
    dbc = root / "5875/dbc/AreaTable.dbc"
    dbc.parent.mkdir(parents=True)
    dbc.write_bytes(
        struct.pack("<4s4I", b"WDBC", 3, 25, 100, len(strings)) + b"".join(rows) + strings
    )
    # Zone frame covering tile (32, 32): world Y 0..-533 west-to-east, X 0..-355.
    strings = b"\0TestZone\0"
    frame = struct.pack("<4I4f", 1, 0, 10, 1, 0, -533.3333, 0, -355.5555)
    (root / "5875/dbc/WorldMapArea.dbc").write_bytes(
        struct.pack("<4s4I", b"WDBC", 1, 8, 32, len(strings)) + frame + strings
    )
    maps = root / "maps"
    maps.mkdir()
    # The eastern quarter (cell gy >= 12) belongs to a neighboring zone.
    cells = [102 if index % 16 >= 12 else 101 for index in range(256)]
    (maps / "0003232.map").write_bytes(
        struct.pack("<4s4s8I", b"MAPS", b"z1.4", 40, 520, 0, 0, 0, 0, 0, 0)
        + struct.pack("<4sHH", b"AREA", 0, 101)
        + struct.pack("<256H", *cells)
    )


def main():
    stop = threading.Event()
    ready = threading.Event()
    address = []
    bridge_requests = []
    bridge_state = {
        "agent": None,
        "guid": None,
        "status": "idle",
        "viewer_connected": True,
        "bridge_connected": True,
    }
    with tempfile.TemporaryDirectory(prefix="wowswarm-map-test-") as directory:
        root = Path(directory)
        fixture_data(root)
        app = Dashboard()
        app.store.areas = AreaLookup(root)
        app.dream_dir = root / "dreams"
        app.dream_dir.mkdir()
        (app.dream_dir / "trial.json").write_text(
            json.dumps(
                {
                    "phase": "logout_warning",
                    "deadline": time.time() + 180,
                    "cycle": 2,
                    "groups": {
                        "dream": {"quest_rewards": 4, "xp": 210},
                        "control": {"quest_rewards": 2, "xp": 130},
                    },
                    "logout_counts": {"recorded": 10, "safe": 9, "acknowledged": 8},
                    "agents": {
                        "99": {
                            "arm": "dream",
                            "warning_prompts": 3,
                            "dream_prompts": 2,
                            "logout": {"safe": True, "acknowledged": True},
                            "proposals": [
                                {
                                    "kind": "waypoint",
                                    "change": "Check the road to the west.",
                                    "waypoint": {"map_id": 0, "x": 31, "y": -25},
                                }
                            ],
                            "maps": ["99-1-zone.png", "99-1-local.png"],
                        }
                    },
                }
            )
        )
        Image.new("RGB", (32, 32)).save(app.dream_dir / "99-1-zone.png")
        app.art_dir = root / "zone-art"
        app.art_dir.mkdir()
        Image.new("RGB", (256, 160), (150, 116, 70)).save(app.art_dir / "0-10.jpg")
        with ZipFile(app.art_dir / "0-10.player-map.zip", "w") as bundle:
            for name, size, color in (
                ("base.png", (256, 160), (164, 140, 94)),
                ("visible.png", (128, 160), (81, 121, 68)),
                ("hidden.png", (128, 160), (189, 70, 90)),
            ):
                output = io.BytesIO()
                Image.new("RGB", size, color).save(output, "PNG")
                bundle.writestr(name, output.getvalue())
            bundle.writestr(
                "layers.json",
                json.dumps(
                    [
                        {"flags": [101], "tiles": [["visible.png", 0, 0]]},
                        {"flags": [102], "tiles": [["hidden.png", 128, 0]]},
                    ]
                ),
            )
        icons = root / "item-icons"
        icons.mkdir()
        Image.new("RGBA", (64, 64), (170, 125, 55, 255)).save(icons / "jerky.png")
        (icons / "manifest.json").write_text(json.dumps({"9002": "jerky.png"}))
        (icons / "abilities.json").write_text(json.dumps({"Heal Rank 1": "heal.png"}))
        Image.new("RGBA", (64, 64), (50, 200, 130, 255)).save(icons / "heal.png")
        app.icon_dir = icons
        app.ability_icons = app._load_icon_manifest(abilities=True)
        app.icon_manifest = app._load_icon_manifest()

        async def fake_bridge(reader, writer):
            head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
            method, path, _ = head[0].split()
            headers = {
                key.lower(): value.strip()
                for key, _, value in (line.partition(":") for line in head[1:-2])
            }
            body = await reader.readexactly(int(headers.get("content-length", "0")))
            bridge_requests.append((method, path, headers, body))
            if method == "POST":
                request = json.loads(body)
                bridge_state.update(agent=request["agent"], guid=request["guid"], status="attached")
                status = "202 Accepted"
            else:
                status = "200 OK"
            encoded = json.dumps(bridge_state).encode()
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(encoded)}\r\nConnection: close\r\n\r\n".encode()
                + encoded
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async def serve():
            bridge_server = await asyncio.start_server(fake_bridge, "127.0.0.1", 0)
            bridge_port = bridge_server.sockets[0].getsockname()[1]
            app.viewer_url = f"http://127.0.0.1:{bridge_port}"
            app.live = LiveStream("http://127.0.0.1:1")
            app.viewer_token = "browser-test-token"
            server = await asyncio.start_server(app.handle, "127.0.0.1", 0, limit=8192)
            address.append(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
            ready.set()
            async with server, bridge_server:
                while not stop.is_set():
                    await asyncio.sleep(0.05)

        thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
        thread.start()
        assert ready.wait(5), "test server didn't start"
        try:
            run_browser(address[0], bridge_requests, app.dream_dir)
        finally:
            stop.set()
            thread.join(5)


def run_browser(base, bridge_requests, dream_dir):

    history_page = 25

    def send(index, map_id=0, x=-10, o=0, llm_text="Thinking about the next step"):
        report = {
            "guid": str(index),
            "name": f"Synthetic{index:03}",
            "race": "human",
            "class": "warrior",
            "gender": "male",
            "level": 12,
            "map": map_id,
            "explored_area_flags": [101],
            "observed_at": 1,
            "position": {"x": x, "y": -10, "z": 4, "o": o},
            "stats": {"health": 240, "max_health": 300},
            "quests": [
                {
                    "quest_id": 7,
                    "slot": 0,
                    "counts": [3, 0, 0, 0],
                    "complete": False,
                    "failed": False,
                    "timer": 0,
                    "title": "Kobold Camp Cleanup",
                    "objective_text": "Kill 10 Kobold Vermin, then return to Marshal McBride.",
                    "objective_lines": ["", "", "", ""],
                    "objectives": [
                        {
                            "creature_id": 6,
                            "kill_count": 10,
                            "required_item_id": 0,
                            "required_item_count": 0,
                            "label": "Kobold Vermin",
                        },
                        {
                            "creature_id": 0,
                            "kill_count": 0,
                            "required_item_id": 0,
                            "required_item_count": 0,
                            "label": "",
                        },
                        {
                            "creature_id": 0,
                            "kill_count": 0,
                            "required_item_id": 0,
                            "required_item_count": 0,
                            "label": "",
                        },
                        {
                            "creature_id": 0,
                            "kill_count": 0,
                            "required_item_id": 0,
                            "required_item_count": 0,
                            "label": "",
                        },
                    ],
                }
            ],
        }
        if index == 99:
            report["inventory"] = {
                "items": {
                    "25": {
                        "name": "Worn Shortsword",
                        "quality": "poor",
                        "category": "Weapon",
                        "subtype": "One-handed sword",
                        "display_id": 9004,
                        "item_level": 2,
                        "required_level": 1,
                    },
                    "117": {
                        "name": "Tough Jerky",
                        "quality": "normal",
                        "category": "Consumable",
                        "subtype": "Cheese Or Bread",
                        "display_id": 9002,
                        "item_level": 5,
                        "required_level": 1,
                    },
                    "752": {
                        "name": "Red Burlap Bandana",
                        "quality": "normal",
                        "category": "Quest item",
                        "subtype": "Quest",
                        "display_id": 0,
                        "item_level": 1,
                        "required_level": 0,
                    },
                    "4500": {
                        "name": "Linen Bag",
                        "quality": "normal",
                        "category": "Bag",
                        "subtype": "",
                        "display_id": 9003,
                        "item_level": 5,
                        "required_level": 0,
                    },
                },
                "equipment": [None] * 15 + [{"entry": 25, "count": 1}] + [None] * 3,
                "bags": [
                    {
                        "name": "Backpack",
                        "bag_entry": 0,
                        "slots": [{"entry": 117, "count": 3}] + [None] * 15,
                    },
                    {
                        "name": "Linen Bag",
                        "bag_entry": 4500,
                        "slots": [None, {"entry": 117, "count": 5}, None, None],
                    },
                ],
            }
            report["journal"] = [
                {
                    "seq": 1,
                    "t": 101.0,
                    "kind": "quest_accepted",
                    "text": "quest accepted: quest_id=790",
                },
                {
                    "seq": 2,
                    "t": 102.0,
                    "kind": "chat",
                    "text": "Mira [say]: Meet me at the gate",
                },
            ]
            report["learning"] = {
                "role": "experienced",
                "quest": "Lost Necklace",
                "status": "running",
                "lesson": {
                    "source": "A Threat Within",
                    "when": "A quest names a recipient in its objective.",
                    "strategy": "Read the objective before choosing a destination.",
                    "evidence": [{"step": 2, "summary": "turn_in · rewarded"}],
                },
            }
            report["llm"] = {
                "active": {
                    "id": 2,
                    "kind": "planner",
                    "model": "qwen2.5:14b",
                    "status": "streaming",
                    "input": "planner context for the next step",
                    "text": llm_text,
                    "duration_seconds": 0.4,
                    "prompt_tokens": 900,
                    "completion_tokens": 12,
                    "finish_reason": "",
                    "error": "",
                    "started_at": 103.0,
                    "updated_at": 103.4,
                },
                "recent": [
                    {
                        "id": 1,
                        "kind": "planner",
                        "model": "qwen2.5:14b",
                        "status": "completed",
                        "input": json.dumps(
                            {"goal": "Talk to Hana'zua", "observations": {"nearby": ["Hana'zua"]}}
                        ),
                        "text": json.dumps(
                            {
                                "action": "turn_in",
                                "target": "Hana'zua",
                                "choice": "1",
                                "reason": "ask",
                            }
                        ),
                        "duration_seconds": 1.2,
                        "prompt_tokens": 800,
                        "completion_tokens": 18,
                        "finish_reason": "stop",
                        "error": "",
                        "started_at": 100.0,
                        "updated_at": 101.2,
                        "action_result": {
                            "status": "needs_replan",
                            "reason": "not_visible",
                            "revision": "authored-trial",
                        },
                    }
                ],
            }
        if report.get("llm") and llm_text == "A new streamed token":
            recent = report["llm"]["recent"][0]
            for index in range(history_page):
                older = {
                    **recent,
                    "id": 100 + index,
                    "started_at": float(10 + index),
                    "updated_at": float(10 + index),
                    "text": json.dumps(
                        {"action": "move_by_bearing", "heading": "E", "reason": f"Pass {index}"}
                    ),
                    "action_result": {"status": "done", "reason": "arrived"},
                }
                if index == 0:
                    older["action_result"] = {
                        "status": "interrupted",
                        "reason": "Reaction interrupted this action.",
                        "reaction": {
                            "skill": "gather",
                            "status": "needs_replan",
                            "reason": "node out of view",
                        },
                    }
                report["llm"]["recent"] = [older]
                history_request = urllib.request.Request(
                    base + "/api/telemetry",
                    data=json.dumps(report).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(history_request, timeout=2):
                    pass
            report["llm"]["recent"] = [recent]
        request = urllib.request.Request(
            base + "/api/telemetry",
            data=json.dumps(report).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            assert response.status == 204

    def send_skills():
        cards = [
            {
                "name": f"search_{index:03}",
                "revision": "1",
                "description": "Search a sector.",
                "tags": ["movement"],
                "inputs": ["heading"],
                "metrics": {"successes": 2, "failures": 1, "interruptions": 0, "progress": 0},
            }
            for index in range(85)
        ]
        cards.append(
            {
                **cards[-1],
                "name": "safe_search",
                "revision": "authored-trial",
                "tags": ["authored"],
                "trial_status": "rejected",
                "active_revision": "43",
                "starter_revision": "43",
                "hypothesis": {
                    "claim": "Reach a visible target with less movement.",
                    "metric": "displacement_yards",
                    "minimum_improvement": 5,
                },
                "comparison": {
                    "starter_value": 16,
                    "candidate_value": 13,
                    "improvement": 3,
                    "verdict": "not_improved",
                },
                "guidance": {
                    "episode_observation": "Combat interrupted the search.",
                    "when_to_use": "An unsafe approach is visible.",
                    "how_to_use": "Supply the intended heading.",
                },
            }
        )
        request = urllib.request.Request(
            base + "/api/skill-catalog",
            data=json.dumps({"guid": "99", "total": len(cards), "cards": cards}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            assert response.status == 204

    def send_lifecycle(
        *, trial_running=False, local=False, exchange=None, searching=False, subgoal=None
    ):
        payload = {
            "guid": "99",
            "lifecycle": {
                "plan": {
                    "goal": "Deliver the necklace",
                    "skill": "follow_road_segment",
                    "version": 12,
                    "status": "progress",
                    "outcome_unknown": True,
                    "attempts": 1,
                    "arguments": "heading=S · yards=45",
                },
                "decision": {
                    "action": "follow_road_segment",
                    "reason": "The guide pointed south.",
                    "arguments": "heading=S · avoid_combat=true",
                },
                "active_skills": [
                    {"id": 1, "skill": "follow_road_segment", "revision": "43"},
                    {
                        "id": 2,
                        "parent": 1,
                        "skill": "move_by_bearing",
                        "revision": "43",
                        "arguments": "yards=15",
                    },
                ],
                "timeline": [
                    {
                        "time": 103,
                        "kind": "reaction_outcome",
                        "phase": "act",
                        "title": "retreat",
                        "detail": "Out of combat",
                    }
                ],
                "control": {
                    "policy": "balanced",
                    "last_decision": {
                        "phase": "contact",
                        "tactic": "retreat",
                        "reason": "Two attackers closed in.",
                    },
                    "prediction": dict(
                        mode="active",
                        examples=25,
                        decisions=9,
                        changed=2,
                        scope="escape",
                        reference="A",
                        chosen="B",
                    ),
                    "metrics": {"local_actions": 4, "superseded": 1, "planner_calls": 2},
                    "last_skill_effects": {
                        "action": "repair",
                        "observations": [
                            {
                                "kind": "repaired",
                                "status": "verified",
                                "slot": "main_hand",
                                "durability_gain": 20,
                            }
                        ],
                    },
                    "intention": {
                        "objective": "Reach the guide at the river",
                        "status": "reconsider",
                        "fallback": "Scout the western ford.",
                        "progress": {
                            "event": "area_discovered",
                            "verified_count": 1,
                            "last_verified": {"sequence": 63},
                        },
                    },
                    "encounters": {
                        "completed": 12,
                        "active": {
                            "attacker_count": 1 if trial_running else 2,
                            "last_choice": "retreat",
                        },
                        "recent": [{"returned_to_work": True, "deaths": 1}],
                    },
                },
                "episodes": [
                    {
                        "id": "episode-test",
                        "time": 102,
                        "kind": "death",
                        "status": "accepted",
                        "observation": "A hostile blocked the road.",
                        "strategy": "Scout a route around the pack.",
                        "skill": "safe_search",
                        "revision": "authored-example",
                        "evidence": [41, 45],
                    },
                    {"id": "episode-new", "kind": "action_cycle", "status": "reflecting"},
                    {
                        "id": "episode-trial",
                        "kind": "death",
                        "status": "pending",
                        "skill": "safe_search",
                        "revision": "new-candidate",
                    },
                ],
                "memory": {"world": 14, "episode": 2, "social": 3},
                "character_history": {
                    "scope": "journal",
                    "counts": {"deaths": 3, "quest_rewards": 7, "resurrections": 2},
                    "distance_yards": 460,
                    "route": [[0, -40, -60, 95, 1], [0, -20, -30, 101, 1]],
                    "visits": [{"time": 101, "zone": "Test Zone", "subzone": "Test Village"}],
                },
                "world_facts": [
                    {
                        "kind": "loot_source",
                        "name": "Item #752",
                        "time": 101,
                        "detail": "Seen in loot from Defias Thug.",
                        "confidence": "observed",
                        "source": "SMSG_LOOT_RESPONSE",
                        "sequence": 47,
                    },
                    {
                        "kind": "quest",
                        "name": "Brotherhood of Thieves",
                        "time": 100,
                        "detail": "Bring twelve bandanas to Deputy Willem.",
                    },
                ],
                "search_map": {
                    "quest": "Deliver the necklace",
                    "origin": "The guide",
                    "clue": "West down the road",
                    "local_map": {"cell_yards": 25, "rows": ["G@=", "?+?"]},
                    "world_map": {"cell_yards": 500, "rows": ["?@?"]},
                    "view": {
                        "map": 0,
                        "zone": 10,
                        "origin": [-10, -60],
                        "north_top": 0,
                        "west_left": -60,
                    },
                    "guesses": [
                        {
                            "target": "Recipient",
                            "north": 0,
                            "west": 50,
                            "status": "done",
                            "cell": [0, 2],
                            "result": "Checked ground.",
                        }
                    ],
                },
            },
        }
        if local:
            report = payload["lifecycle"]
            report["decision"] = {}
            report["plan"].update(skill="fight", arguments="target=0xF130000000000039")
            report["active_skills"] = [dict(skill="fight", arguments=report["plan"]["arguments"])]
            report["local_plan"] = dict(
                time=201,
                action="fight",
                subject="A nearby wolf",
                sequence="fight",
                target="0xF130000000000039",
                options=3,
                elapsed_ms=2.42,
            )
            report["timeline"] = [
                dict(
                    kind="step",
                    title="move_by_bearing",
                    status="interrupted",
                    detail="Interrupted by combat",
                )
            ]
        if searching:
            args = "target=Kobold Vermin · quest=7"
            report["plan"].update(skill="explore_for", arguments=args)
            report["active_skills"] = [dict(skill="explore_for", arguments=args)]
            report["local_plan"].update(
                action="explore_for",
                subject="Kobold Vermin",
                sequence="explore_for",
                target="Kobold Vermin",
                options=8,
            )
        if exchange:
            payload["lifecycle"]["correspondence"] = exchange
        payload["lifecycle"]["subgoal"] = subgoal
        if trial_running:
            payload["lifecycle"]["active_skills"].append(
                {"id": 3, "skill": "safe_search", "revision": "new-candidate"}
            )
        request = urllib.request.Request(
            base + "/api/agent-lifecycle",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            assert response.status == 204

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors, details = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on(
            "request",
            lambda request: (
                details.append(request.url) if "/api/characters/" in request.url else None
            ),
        )
        try:
            page.goto(base)
            expect(page.locator("#workspace-empty")).to_be_visible()
            expect(page.locator("#viewport")).to_be_hidden()
            expect(page.locator("#inspector")).to_be_hidden()
            assert not details, "no character reports exist yet"
            # Run spatial boundary and density checks against the shipped module.
            result = page.evaluate("""async () => {
                const {cluster, project} = await import('/map.js');
                const make = (guid, x, y) => ({x, y, character: {guid: String(guid)}});
                const dense = cluster(Array.from({length: 1000}, (_, i) => make(i, 100, 100)));
                const boundary = cluster([make(1, 29, 0), make(2, 31, 0)]);
                const separated = cluster([make(1, 0, 0), make(2, 31, 0)]);
                const stable = cluster([make(2, 31, 0), make(1, 29, 0)]);
                return {dense: dense.length, members: dense[0].members.length,
                    boundary: boundary.length, separated: separated.length,
                    stableLeader: stable[0].members[0].guid,
                    unsupported: project({map: 33, position: {x: 1, y: 1}}),
                    known: project({map: 0, position: {x: -8833, y: 626}})};
            }""")
            assert result["dense"] == 1 and result["members"] == 1000
            assert result["boundary"] == 1 and result["separated"] == 2
            assert result["stableLeader"] == "1" and result["unsupported"] is None
            assert result["known"] is not None
            for index in range(1, 101):
                send(index)
            send(101, map_id=33)
            send_skills()
            send_lifecycle()
            expect(page.locator("#inspector")).to_be_visible()
            expect(page.locator("#viewport")).to_be_hidden()
            page.locator("#toggle-world").click()
            expect(page.locator("#stage img")).to_have_count(2)
            expect(page.locator(".pin.stack")).to_have_text("100")
            expect(page.locator("#inspector")).to_be_hidden()
            page.locator(".pin.stack").click()
            expect(page.locator("#group-roster button")).to_have_count(40)
            page.locator("#group-search").fill("Synthetic099")
            page.locator("#group-roster button").filter(has_text="Synthetic099").click()
            page.locator("#close-detail").click()
            expect(page.locator("#character-list .character-list-item")).to_have_count(101)
            expect(page.locator("#characters-total")).to_have_text("101")
            page.locator('#character-list .character-list-item[data-guid="99"]').click()
            expect(page.locator("#detail h2")).to_have_text("Synthetic099")
            expect(page.locator("#inspector-tabs")).to_be_visible()
            expect(page.locator("#tab-button-agent")).to_have_attribute("aria-pressed", "true")
            expect(page.locator("#tab-agent")).to_be_visible()
            expect(page.locator("#tab-button-character")).to_have_attribute("aria-pressed", "false")
            expect(page.locator("#tab-character")).to_be_hidden()
            expect(page.locator("#agent-journal .agent-event")).to_have_count(2)
            expect(page.locator("#agent-journal")).to_contain_text("quest accepted")
            expect(page.locator("#agent-journal-count")).to_have_text("2")
            dreaming = page.locator("#agent-dreaming")
            expect(dreaming).to_be_visible()
            expect(dreaming).to_contain_text("Logout in")
            expect(dreaming).to_contain_text("Server acknowledged logout")
            dreaming.get_by_text("Latest review").click()
            expect(dreaming).to_contain_text("Map 0 · X 31 · Y -25")
            expect(dreaming.get_by_role("link", name="Zone map")).to_have_attribute(
                "href",
                "/api/dreaming/maps/99-1-zone.png",
            )
            assert page.request.get(base + "/api/dreaming/maps/99-1-zone.png").ok
            assert not page.request.get(base + "/api/dreaming/maps/99-1-invalid.png").ok
            fleet_panel = page.locator("#fleet-dreaming")
            fleet_panel.locator("summary").click()
            expect(fleet_panel).to_contain_text("4 rewards · 210 XP")
            lifecycle = page.locator("#agent-lifecycle")
            control = lifecycle.locator("#agent-control")
            expect(control).to_be_visible()
            expect(control).to_contain_text("Last skill effects")
            expect(control).to_contain_text("verified · main hand · +20 durability")
            expect(control).to_contain_text("Reach the guide at the river")
            expect(control).to_contain_text("reconsider")
            expect(control).to_contain_text("area discovered · journal #63")
            expect(control).to_contain_text("Scout the western ford.")
            expect(control).to_contain_text("contact · retreat")
            expect(control).to_contain_text("1 reply superseded")
            expect(control).to_contain_text("Encounter history")
            expect(control).to_contain_text("25 private examples")
            expect(control).to_contain_text("2 changed vs starter")
            expect(control).to_contain_text("Starter chose A")
            expect(control).to_contain_text("2 attackers observed")
            overlay = browser.new_page()
            overlay.on("pageerror", lambda error: errors.append(str(error)))
            overlay.route(
                "**/api/viewer",
                lambda route: route.fulfill(
                    json={"status": "attached", "viewer_connected": True, "guid": "99"}
                ),
            )
            overlay.goto(base + "/stream-overlay")
            expect(overlay.locator("#encounter-count")).to_have_text("12 recorded")
            expect(overlay.locator("#encounter-rows")).to_contain_text("Work resumed")
            expect(overlay.locator("#encounter-rows")).to_contain_text("1 death")
            expect(overlay.locator("#action")).to_have_text("move by bearing")
            expect(overlay.locator("#action-detail small")).to_have_text(["yards"])
            expect(overlay.locator("#action-detail strong")).to_have_text(["15"])
            expect(overlay.locator("#context-detail")).to_have_text("Waiting for a response")

            expect(overlay.locator("#shared-status")).to_have_text("Idle")
            scroller = overlay.locator("#telemetry-window")
            viewport = scroller.bounding_box()
            work = dict(
                name="Otherplayer",
                model="qwen3.8:27b",
                task="Answering Alice",
                detail="Where is the inn? <b>test</b> " * 6,
                seconds=12,
            )
            overlay.route("**/api/shared-model", lambda route: route.fulfill(json=work))
            expect(overlay.locator("#shared-title")).to_have_text("Shared 27B")
            expect(overlay.locator("#shared-status")).to_have_text("In flight · 12s")
            expect(overlay.locator("#shared-name")).to_have_text("Otherplayer")
            expect(overlay.locator("#shared-task")).to_have_text("Answering Alice")
            expect(overlay.locator("#shared-detail")).to_contain_text("<b>test</b>")
            assert scroller.bounding_box() == viewport
            overlay.unroute("**/api/shared-model")
            expect(overlay.locator("#shared-status")).to_have_text("Idle")
            expect(overlay.locator("#shared-name")).to_have_text("Last · Otherplayer")
            expect(overlay.locator("#gear-wear")).to_have_text("Avg durability —")
            expect(overlay.locator("#wallet")).to_have_text("—")
            funds = dict(money=12345, equipment_durability_pct=100)

            ranking = dict(
                source="planner",
                rows=[
                    dict(rank=1, action="fight", detail="A nearby wolf", score=0.52, selected=True),
                    dict(
                        rank=2,
                        action="move_by_bearing",
                        detail="NE 30 yd",
                        score=0.38,
                        selected=False,
                    ),
                    dict(rank=3, action="rest", score=-0.21, selected=False),
                ],
            )

            delayed = False

            def local_character(route):
                data = route.fetch().json()
                data["stats"].update(funds)
                data["ranking"] = ranking
                data["stale"] = delayed
                data.pop("llm", None)
                data["lifecycle"]["episodes"] = []
                route.fulfill(json=data)

            overlay.route("**/api/characters/99", local_character)
            expect(overlay.locator("#context-detail")).to_have_text("The guide pointed south.")
            send_lifecycle(local=True)
            expect(overlay.locator("#planner-source")).to_have_text("Local planner")
            expect(overlay.locator("#action")).to_have_text("fight")
            expect(overlay.locator("#action-detail small")).to_have_text(["target"])
            expect(overlay.locator("#action-detail strong")).to_have_text(["A nearby wolf"])
            expect(overlay.locator("#plan-detail")).to_contain_text("3 candidate plans")
            expect(overlay.locator("#context-title")).to_have_text("Last survival check")
            expect(overlay.locator("#context-detail")).to_contain_text("retreat")
            expect(overlay.locator("#receipt")).to_contain_text("Interrupted by combat")
            expect(overlay.locator(".rail")).not_to_contain_text("0xF130")
            assert overlay.locator(".rail").evaluate("el => el.scrollHeight <= el.clientHeight")
            expect(overlay.locator(".work #ranking-title")).to_have_text("Plan scores")
            expect(overlay.locator("#rank-rows li")).to_have_count(3)
            expect(overlay.locator("#rank-rows li").nth(1)).to_contain_text("NE 30 yd")
            pick = overlay.locator("#rank-rows [data-selected=true]")
            expect(pick).to_contain_text("fight")
            expect(overlay.locator("#rank-rows img")).to_have_count(0)
            plans = ranking
            ranking = dict(
                source="combat",
                rows=[
                    dict(rank=i, action=name, score=-i / 20, selected=i == 5)
                    for i, name in [
                        (1, "Autoattack"),
                        (2, "Bolt"),
                        (3, "Shock"),
                        (5, "Heal Rank 1"),
                    ]
                ],
            )
            expect(overlay.locator(".work #ranking-title")).to_have_text("Combat scores")
            assert overlay.locator("#rank-rows").evaluate(
                "el => el.getBoundingClientRect().bottom <= "
                "el.closest('.work').getBoundingClientRect().bottom"
            )
            expect(pick).to_contain_text("Heal Rank 1")
            expect(overlay.locator("#rank-rows img")).to_have_count(1)
            expect(pick.locator("img")).to_be_visible()
            assert pick.locator("img").evaluate("i => i.naturalWidth === 64 && i.width === 18")
            expect(pick).to_contain_text("-0.250")
            expect(overlay.locator("#rank-rows li")).to_have_count(4)
            assert overlay.locator(".rail").evaluate("el => el.scrollHeight <= el.clientHeight")
            ranking["rows"][-1]["action"] = "Unknown Rank 1"
            expect(pick).to_contain_text("Unknown Rank 1")
            expect(pick.locator("img")).to_be_hidden()
            ranking["rows"][-1]["action"] = "approach"
            expect(pick.locator("img")).to_have_count(0)
            delayed = True
            expect(overlay.locator("#ranking")).to_be_hidden()
            delayed = False
            ranking = plans
            expect(overlay.locator(".work #ranking-title")).to_have_text("Plan scores")
            expect(overlay.locator("#wallet")).to_have_text("1g 23s 45c")
            expect(overlay.locator("#gear-wear")).to_have_text("Avg durability 100%")
            assert overlay.locator(".group-title").evaluate_all(
                "rows => rows.every(row => [row, ...row.children]"
                ".every(el => el.scrollWidth <= el.clientWidth))"
            )
            exchange = dict(
                question="Where can I find a Pearl?",
                channel="whisper",
                direction="outgoing",
                peer="Mira",
                sent=time.time() - 185,
                expires=time.time() + 240,
                phase="Waiting for advice",
            )
            send_lifecycle(local=True, exchange=exchange)
            expect(overlay.locator("#pending-question")).to_have_text(exchange["question"])
            expect(overlay.locator("#pending-time")).to_contain_text("Waiting 3:")
            exchange.update(
                answer="I looted a Pearl from a Tide Crab.",
                received=time.time(),
                phase="Unverified lead",
            )
            send_lifecycle(local=True, exchange=exchange)
            expect(overlay.locator("#exchange-answer")).to_have_text(exchange["answer"])
            expect(overlay.locator("#exchange-state")).to_have_text("Unverified lead")
            expect(overlay.locator("#action")).to_have_text("fight")
            assert overlay.locator(".rail").evaluate("el => el.scrollHeight <= el.clientHeight")
            # Changing from one to two arguments must not move the scrolling viewport.
            viewport = overlay.locator("#telemetry-window")
            bounds = viewport.bounding_box()
            send_lifecycle(local=True, exchange=exchange, searching=True)
            expect(overlay.locator("#action")).to_have_text("explore for")
            assert viewport.bounding_box() == bounds
            expect(overlay.locator("#action-detail small")).to_have_text(["target", "quest"])
            expect(overlay.locator("#action-detail strong")).to_have_text(
                ["Kobold Vermin", "Kobold Camp Cleanup"]
            )
            expect(overlay.locator("#plan-detail")).to_contain_text("8 candidate plans")
            assert overlay.locator(".rail").evaluate("el => el.scrollHeight <= el.clientHeight")
            send_lifecycle(local=True)
            expect(overlay.locator("#action")).to_have_text("fight")
            expect(overlay.locator("#pending")).to_be_hidden()
            expect(overlay.locator("#exchange-answer")).to_have_text(exchange["answer"])
            send_lifecycle(
                local=True, exchange=dict(exchange, question="How far?", answer="", received=None)
            )
            expect(overlay.locator("#pending-question")).to_have_text("How far?")
            expect(overlay.locator("#exchange-question")).to_have_text(exchange["question"])
            expect(overlay.locator("#exchange-answer")).to_have_text(exchange["answer"])
            expect(overlay.locator("#context")).to_be_visible()
            expect(overlay.locator("#encounters")).to_be_visible()
            # Live polls must not rewind the feed or displace the game and current skill.
            frame = overlay.locator("#telemetry-window")
            assert frame.evaluate("el => el.scrollHeight > el.clientHeight")
            fixed = [
                overlay.locator(key).bounding_box()
                for key in ("#overlay .game-frame", ".work", "#session")
            ]
            overlay.wait_for_function(
                """() => new DOMMatrix(getComputedStyle(
                    document.querySelector('#telemetry-feed')).transform).m42 < -20""",
                timeout=8000,
            )
            assert fixed == [
                overlay.locator(key).bounding_box()
                for key in ("#overlay .game-frame", ".work", "#session")
            ]
            send_lifecycle(local=True)
            expect(overlay.locator("#pending")).to_be_hidden()
            expect(overlay.locator("#exchange-answer")).to_have_text(exchange["answer"])
            funds.update(money=0, equipment_durability_pct=0)
            expect(overlay.locator("#wallet")).to_have_text("0g 0s 0c")
            expect(overlay.locator("#gear-wear")).to_have_text("Avg durability 0%")
            url = base + "/api/consultation"
            report = dict(
                session="abc",
                name="Player",
                guid="99",
                model="qwen3.8:27b",
                seconds=94,
                subject="Stalled in town",
                replay=False,
                phase="investigating",
                turn=1,
                reads=[],
                advice="",
            )
            panel = overlay.locator("#consultation")
            assert overlay.request.post(url, data=report).ok
            expect(panel).to_contain_text("Live consultation")
            expect(panel).to_contain_text("Reading the stall report")
            report.update(turn=2, reads=[dict(request="read_events()", result="2 matches")])
            assert overlay.request.post(url, data=report).ok
            expect(panel).to_contain_text("read_events()")
            expect(panel).to_contain_text("2 matches")
            report.update(phase="advice", advice="Check the road.")
            assert overlay.request.post(url, data=report).ok
            expect(panel).to_contain_text("Check the road.")
            goal = dict(
                subject="Guide",
                evidence="observe",
                attempts=3,
                limit=12,
                yards=240,
                followups=0,
                maximum=2,
                status="active",
            )
            send_lifecycle(local=True, searching=True, subgoal=goal)
            expect(panel).to_be_hidden()
            expect(overlay.locator("#context-meta")).to_contain_text("3/12 steps")
            expect(overlay.locator("#context-detail")).to_contain_text("Find Guide")
            assert overlay.locator(".rail").evaluate("el => el.scrollHeight <= el.clientHeight")
            send_lifecycle(local=True, subgoal=dict(goal, status="follow-up", reason="no progress"))
            expect(overlay.locator("#context-title")).to_have_text("Follow-up queued")
            send_lifecycle(local=True)
            assert overlay.request.post(url, data=dict(report, phase="offline")).ok
            expect(panel).to_be_hidden()
            report.update(replay=True, reads=report["reads"] * 5)
            assert overlay.request.post(url, data=report).ok
            overlay.route("**/api/viewer", lambda r: r.fulfill(json={"status": "detached"}))
            expect(panel).to_contain_text("Recorded gameplay")
            expect(panel.locator("li")).to_have_count(5)
            assert panel.evaluate("el => el.scrollHeight <= el.clientHeight")
            assert overlay.request.post(url, data=dict(report, phase="offline")).ok
            expect(panel).to_be_hidden()
            overlay.unroute("**/api/viewer")
            overlay.route(
                "**/api/viewer",
                lambda r: r.fulfill(
                    json={"status": "attached", "viewer_connected": True, "guid": "99"}
                ),
            )
            overlay.unroute("**/api/characters/99")
            send_lifecycle()
            send(99)
            pilot = base + "/api/vision-player"
            decision = dict(
                name="Example",
                model="Qwen",
                phase="sent",
                turn=1,
                ms=910,
                key="2",
                action="Fireball",
                observation="A wolf.",
                reason="Attack from range.",
            )
            assert overlay.request.post(pilot, data=decision).ok
            expect(overlay.locator("#overlay")).to_be_hidden()
            expect(overlay.locator("#keystroke")).to_contain_text("Fireball")
            expect(overlay.locator("#intent")).to_have_text("Attack from range.")
            expect(overlay.locator("#sighting")).to_have_text("A wolf.")
            expect(overlay.locator("#timing")).to_contain_text("Key sent")
            assert overlay.request.post(pilot, data=dict(decision, phase="reading", turn=2)).ok
            expect(overlay.locator("#pilot-phase")).to_contain_text("Reading frame 2")
            expect(overlay.locator("#key-history li")).to_have_count(1)
            assert overlay.request.post(pilot, data=dict(name="Example", phase="offline")).ok
            expect(overlay.locator("#vision")).to_be_hidden()
            expect(overlay.locator("#encounter-rows")).to_be_visible()
            overlay.close()
            # Refresh the synthetic client after the independent overlay polling cycles.
            send(99)
            expect(control).to_contain_text("12 recorded")
            expect(control).to_contain_text("Useful work resumed · 1 death")
            expect(lifecycle).to_contain_text("Deliver the necklace")
            expect(lifecycle).to_contain_text("follow_road_segment → move_by_bearing")
            expect(lifecycle).to_contain_text("The guide pointed south.")
            expect(lifecycle.locator(".agent-loop-arguments")).to_have_text(
                [
                    "heading=S · yards=45",
                    "move_by_bearing · yards=15",
                    "heading=S · avoid_combat=true",
                ]
            )
            expect(lifecycle.locator("#agent-phase-list li")).to_have_text(
                ["Plan", "Act", "Observe"]
            )
            expect(page.locator("#agent-learning-phase")).to_have_text("reflecting")
            expect(page.locator("#agent-trial-phase")).to_contain_text(
                "Waiting for a matching action"
            )
            send_lifecycle(trial_running=True)
            expect(control).to_contain_text("1 attacker observed")
            expect(page.locator("#agent-trial-phase")).to_contain_text("Running candidate")
            expect(lifecycle.locator("#agent-lifecycle-state")).to_have_text("Plan · Act")
            send_lifecycle()
            expect(control).to_contain_text("2 attackers observed")
            expect(page.locator("#agent-trial-phase")).to_contain_text(
                "Waiting for a matching action"
            )
            lifecycle.get_by_text("Recent activity", exact=True).click()
            expect(lifecycle.get_by_text("Out of combat", exact=False)).to_be_visible()
            page.set_viewport_size({"width": 390, "height": 844})
            assert control.evaluate(
                "(panel) => panel.scrollWidth <= panel.clientWidth && "
                "getComputedStyle(panel).gridTemplateColumns.split(' ').length === 1"
            ), "control panels should stack without horizontal overflow"
            page.set_viewport_size({"width": 1440, "height": 1000})
            page.locator("#tab-button-learner").click()
            learner = page.locator("#tab-learner")
            learner.get_by_text("Search map", exact=True).click()
            expect(learner.locator("#agent-search-zone-canvas")).to_be_visible()
            expect(learner.locator("#agent-search-zone-note")).to_contain_text(
                "In-game map with the character’s discovered areas"
            )
            learner.locator("#agent-search-zone-toggle").click()
            page.wait_for_function("""() => {
              const canvas = document.querySelector('#agent-search-zone-canvas');
              const pixels = canvas.getContext('2d').getImageData(
                0, 0, canvas.width, canvas.height
              ).data;
              let revealed = 0, base = 0;
              for (let i = 0; i < pixels.length; i += 4) {
                const [r, g, b] = [pixels[i], pixels[i + 1], pixels[i + 2]];
                if (r > 175 && g < 85 && b > 75 && b < 105) return false;
                if (r > 70 && r < 95 && g > 112 && g < 130) revealed++;
                if (r > 155 && r < 175 && g > 131 && g < 150) base++;
              }
              return revealed > 100 && base > 100;
            }""")
            learner.get_by_text("Coverage grids", exact=True).click()
            expect(learner.locator(".search-map-cell.guess")).to_be_visible()
            expect(learner.locator(".search-map-guesses")).to_contain_text("50 yd west")
            learner.locator("#episode-search").fill("unmatched episode")
            expect(learner.get_by_text("No matching episodes.")).to_be_visible()
            learner.locator("#episode-search").clear()
            learner.locator("#episode-status").select_option("accepted")
            learner.locator("[data-episode=episode-test] summary").click()
            expect(
                learner.get_by_text("Scout a route around the pack.", exact=False)
            ).to_be_visible()
            page.locator("#tab-button-lessons").click()
            expect(page.locator("#agent-lessons")).to_contain_text("14 world facts")
            expect(page.locator("#agent-lessons")).to_contain_text("Journal evidence #41, #45")
            facts = page.locator("#agent-world-facts")
            expect(facts.get_by_text("Red Burlap Bandana", exact=True)).to_be_visible()
            expect(facts).to_contain_text("SMSG_LOOT_RESPONSE #47")
            facts.get_by_role("searchbox", name="Search world facts").fill("Defias Thug")
            expect(facts.get_by_text("Brotherhood of Thieves", exact=True)).to_have_count(0)
            facts.get_by_role("searchbox", name="Search world facts").clear()
            facts.get_by_role("combobox", name="Fact type").select_option("quest")
            expect(facts.get_by_text("Brotherhood of Thieves", exact=True)).to_be_visible()
            expect(facts.get_by_text("Red Burlap Bandana", exact=True)).to_have_count(0)
            learning = page.locator("#agent-learning")
            expect(learning).to_contain_text("Experienced · Lost Necklace")
            expect(learning).to_contain_text("Read the objective before choosing a destination.")
            learning.get_by_text("Evidence from A Threat Within").click()
            expect(learning.get_by_text("Step 2 · turn_in · rewarded")).to_be_visible()
            assert not any("/skills?" in url for url in details)
            page.locator("#tab-button-skills").click()
            skills = page.locator("#agent-skills")
            expect(skills.locator("summary").first).to_contain_text("Skill library")
            expect(page.locator("#agent-skills-count")).to_have_text("86")
            expect(page.locator("#agent-skills-list .agent-skill")).to_have_count(12)
            page.locator("#agent-skills-next").click()
            expect(page.locator("#agent-skills-status")).to_have_text("13–24 of 86")
            page.locator("#agent-skills-search").fill("search_084")
            expect(page.locator("#agent-skills-status")).to_have_text("1–1 of 1")
            expect(page.locator("#agent-skills-list")).to_contain_text("search_084")
            page.locator("#agent-skills-search").fill("")
            page.locator("#agent-skills-kind").select_option("authored")
            expect(page.locator("#agent-skills-status")).to_have_text("1–1 of 1")
            expect(skills.get_by_text("Fallback · 43", exact=True)).to_be_visible()
            skills.get_by_text("safe_search").click()
            evidence = skills.get_by_text("Combat interrupted the search.", exact=False)
            expect(evidence).to_be_visible()
            expect(
                skills.get_by_text("Reach a visible target with less movement.", exact=False)
            ).to_be_visible()
            expect(skills.get_by_text("Starter 16 · Candidate 13 · not improved")).to_be_visible()
            skills.locator("summary").first.click()
            expect(page.locator("#agent-skills-search")).to_be_hidden()
            expect(page.locator("#viewport")).to_be_hidden()
            expect(page.locator("#minimap-canvas")).to_be_visible()
            expect(page.locator("#minimap-caption")).to_contain_text("Test Zone")
            expect(page.locator("#agent-phase-list [data-phase=Act]")).to_have_class("active")
            assert page.locator("#agent-loop-pointer").evaluate(
                "(element) => getComputedStyle(element).transitionDuration.split(',')[0] !== '0s'"
            )
            page.emulate_media(reduced_motion="reduce")
            assert page.locator("#agent-loop-pointer").evaluate(
                "(element) => getComputedStyle(element).transitionDuration === '0s'"
            )
            page.emulate_media(reduced_motion="no-preference")
            page.get_by_role("button", name="Open the full zone map").click()
            expect(page.locator("#tab-location")).to_be_visible()
            expect(page.locator("#viewport")).to_be_hidden()
            page.locator("#tab-button-agent").click()
            page.locator("#tab-button-planner").click()
            expect(page.locator("#agent-llm .agent-llm-call")).to_have_count(2)
            feed = page.locator("#agent-llm-detail")
            expect(feed).to_contain_text("Thinking about the next step")
            expect(page.locator("#agent-llm-state")).to_have_text("streaming")
            page.get_by_role("button", name="Pause feed").click()
            expect(page.locator("#agent-llm-state")).to_have_text("Paused")
            with page.expect_response(lambda resp: resp.url.endswith("/api/characters/99")):
                send(99, llm_text="A new streamed token")
            expect(feed).to_contain_text("Thinking about the next step")
            expect(feed).not_to_contain_text("A new streamed token")
            page.get_by_role("button", name="Resume live").click()
            expect(feed).to_contain_text("A new streamed token")
            page.set_viewport_size({"width": 920, "height": 510})
            journal_heading = page.locator("#agent-journal-heading")
            page.locator("#inspector").evaluate("el => el.scrollTop = el.scrollHeight")
            original_top = journal_heading.bounding_box()["y"]
            send(99, llm_text="\n".join(f"Growing output line {n}" for n in range(75)))
            expect(feed).to_contain_text("Growing output line 74")
            assert abs(journal_heading.bounding_box()["y"] - original_top) <= 2, (
                original_top,
                journal_heading.bounding_box(),
            )
            send(99, llm_text="A short response again")
            expect(feed).to_contain_text("A short response again")
            assert abs(journal_heading.bounding_box()["y"] - original_top) <= 2, (
                original_top,
                journal_heading.bounding_box(),
            )
            page.set_viewport_size({"width": 1440, "height": 1000})
            call = page.locator('#agent-llm-calls button[data-call="1"]')
            expect(call.locator(".agent-llm-args-preview").first).to_have_text(
                'target=Hana\'zua · choice="1"'
            )
            expect(call.locator(".agent-llm-result-preview")).to_have_text(
                "needs_replan · not_visible"
            )
            expect(call).to_have_css("background-color", "rgb(48, 32, 35)")
            expect(page.locator('#agent-llm-calls button[data-call="2"]')).not_to_have_css(
                "background-color", "rgb(48, 32, 35)"
            )
            call.click()
            expect(page.locator("#agent-llm-state")).to_have_text("Paused")
            expect(feed.locator("h4")).to_have_text("turn_in")
            expect(feed.locator(".agent-llm-status")).to_have_text("Response received")
            expect(feed.locator(".agent-llm-meta")).to_contain_text("Call #1")
            expect(feed.locator(".agent-llm-reason")).to_have_text("ask")
            expect(feed.locator(".agent-llm-args dd")).to_have_text(["Hana'zua", '"1"'])
            expect(feed.locator(".agent-llm-goal:not(.agent-llm-result) p")).to_have_text(
                "Talk to Hana'zua"
            )
            expect(feed.locator(".agent-llm-result p")).to_have_text("needs_replan · not_visible")
            revision = feed.get_by_text("Executed revision · authored-trial", exact=True)
            expect(revision).to_be_visible()
            expect(feed.locator(".agent-llm-result")).to_have_css(
                "background-color", "rgb(48, 32, 35)"
            )
            feed.get_by_text("Prompt", exact=True).click()
            expect(feed.locator('details[data-disclosure="prompt"] pre')).to_contain_text(
                '\n  "goal": "Talk to Hana\'zua"'
            )
            feed.get_by_text("Response JSON", exact=True).click()
            expect(feed.locator('details[data-disclosure="response"] pre')).to_contain_text(
                '\n  "action": "turn_in"'
            )
            page.get_by_role("button", name="History", exact=True).click()
            expect(page.locator("#agent-llm-state")).to_have_text("History")
            expect(page.locator("#agent-llm-calls button")).to_have_count(20)
            page.get_by_role("button", name="Load older calls").click()
            expect(page.locator("#agent-llm-calls button")).to_have_count(26)
            page.locator('#agent-llm-calls button[data-call="100"]').click()
            expect(feed.locator(".agent-llm-result p")).to_have_text(
                [
                    "interrupted · Reaction interrupted this action.",
                    "needs_replan · node out of view",
                ]
            )
            expect(feed.get_by_text("Reaction · gather", exact=True)).to_be_visible()
            page.get_by_role("searchbox", name="Search calls").fill("not_visible")
            expect(page.locator("#agent-llm-calls button")).to_have_count(1)
            page.get_by_role("combobox", name="Outcome", exact=True).select_option("successful")
            expect(page.get_by_role("status").filter(has_text="No calls match")).to_be_visible()
            page.get_by_role("combobox", name="Outcome", exact=True).select_option("failed")
            expect(page.locator("#agent-llm-calls button")).to_have_count(1)
            expect(feed.locator(".agent-llm-result p")).to_have_text("needs_replan · not_visible")
            page.get_by_role("button", name="Back to live").click()
            expect(page.locator("#agent-llm-calls button")).to_have_count(2)
            call.click()
            page.screenshot(path="/tmp/wowswarm-agent-feed.png", full_page=True)
            page.set_viewport_size({"width": 390, "height": 844})
            expect(page.locator("#viewport")).to_be_hidden()
            expect(feed.locator("h4")).to_be_visible()
            assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
            page.set_viewport_size({"width": 1440, "height": 1000})
            page.locator("#tab-button-character").click()
            page.locator("#tab-button-sheet").click()
            expect(page.locator("#tab-button-character")).to_have_attribute("aria-pressed", "true")
            expect(page.locator("#tab-character")).to_be_visible()
            expect(page.locator("#viewport")).to_be_hidden()
            expect(page.locator("#minimap-canvas")).to_be_visible()
            expect(page.locator("#tab-agent")).to_be_hidden()
            expect(page.locator("#tab-bags")).to_be_hidden()
            expect(page.locator("#tab-character .metric")).to_have_count(4)
            expect(page.locator("#tab-character .character-figure")).to_contain_text("Warrior")
            expect(page.locator("#tab-character .character-figure")).to_contain_text("Human")
            expect(
                page.locator("#tab-character .character-sheet .item-slot.occupied")
            ).to_have_count(1)
            expect(page.locator("#tab-character .gear-bottom .item-slot.occupied")).to_have_count(1)
            expect(page.locator("#tab-character .character-sheet .item-slot.empty")).to_have_count(
                18
            )
            attach = page.locator("#detail .watch-button:not([aria-controls])")
            expect(attach).to_be_visible()
            expect(attach).to_have_text("Watch in WoW")
            attach.click()
            expect(attach).to_have_text("Watching", timeout=5000)
            page.route(
                "**/live/hls.min.js",
                lambda route: route.fulfill(
                    content_type="text/javascript",
                    body="""window.Hls = class {
                  static isSupported() {return true}
                  static Events = {ERROR:'error'};
                  on() {} destroy() {}
                  loadSource(path) {window.playlist = path}
                  attachMedia(video) {video.dataset.test = 'attached'}
                }""",
                ),
            )
            page.set_viewport_size({"width": 390, "height": 844})
            live = page.get_by_role("button", name="Live stream", exact=True)
            # Check both native HLS and the JS fallback regardless of Chromium build.
            video = page.locator("#live-video")
            video.evaluate("node => {node.canPlayType = () => 'probably'}")
            page.route("**/live/index.m3u8", lambda route: route.abort())
            with page.expect_request("**/live/index.m3u8"):
                live.click()
            live.click()
            video.evaluate("node => {node.canPlayType = () => ''}")
            live.click()
            expect(video).to_have_attribute("data-test", "attached")
            assert page.evaluate("window.playlist") == "/live/index.m3u8"
            page.locator("#live-expand").click()
            expect(page.locator("#live-panel:modal")).to_be_visible()
            page.locator("#live-expand").click()
            expect(page.locator("#live-expand")).to_have_text("Expand video")
            live.click()
            expect(page.locator("#live-panel")).to_be_hidden()
            page.set_viewport_size({"width": 1440, "height": 1000})
            assert any(
                method == "POST"
                and path == "/api/view"
                and headers.get("authorization") == "Bearer browser-test-token"
                and json.loads(body) == {"agent": "Synthetic099", "guid": "99"}
                for method, path, headers, body in bridge_requests
            )

            tooltip = page.locator("#item-tooltip")
            gear = page.locator("#tab-character .character-sheet .item-slot.occupied").first
            gear.hover()
            expect(tooltip).to_be_visible()
            expect(tooltip).to_contain_text("Worn Shortsword")
            expect(tooltip).to_contain_text("Weapon · One-handed sword")
            detail_heading = page.locator("#detail .character-name").element_handle()
            gear_slot = gear.element_handle()
            with page.expect_response(lambda resp: resp.url.endswith("/api/characters/99")):
                send(99)
            assert detail_heading.evaluate("heading => heading.isConnected")
            assert gear_slot.evaluate("slot => slot.isConnected")
            expect(tooltip).to_be_visible()
            page.mouse.move(4, 4)
            expect(tooltip).to_be_hidden()

            page.locator("#tab-button-sheet").focus()
            page.keyboard.press("ArrowRight")
            expect(page.locator("#tab-button-bags")).to_be_focused()
            expect(page.locator("#tab-button-bags")).to_have_attribute("aria-selected", "true")
            expect(page.locator("#tab-bags")).to_be_visible()
            expect(page.locator("#tab-character")).to_be_hidden()

            inventory = page.locator("#inventory-panel")
            expect(inventory).to_be_visible()
            expect(
                inventory.locator(".bag-grid").first.locator(".item-slot.occupied")
            ).to_have_count(1)
            expect(inventory.locator(".bag-grid").first.locator(".item-count")).to_have_text("3")
            expect(
                inventory.locator(".bag-grid").nth(1).locator(".item-slot.occupied")
            ).to_have_count(1)
            page.locator("#inventory-search").fill("jerky")
            expect(page.locator("#inventory-results")).to_contain_text("Tough Jerky")
            expect(page.locator("#inventory-results .inventory-result")).to_have_count(2)
            page.locator("#inventory-search").clear()
            real_icon = inventory.locator(".bag-grid img.item-icon").first
            expect(real_icon).to_be_visible()
            assert real_icon.evaluate("img => img.complete && img.naturalWidth > 0")
            occupied = inventory.locator(".bag-grid .item-slot.occupied").first
            occupied.hover()
            expect(tooltip).to_be_visible()
            expect(tooltip).to_contain_text("Tough Jerky")
            expect(tooltip).to_contain_text("Consumable · Cheese Or Bread")
            expect(tooltip).to_contain_text("Common quality")
            expect(tooltip).to_contain_text("Quantity")
            expect(tooltip).to_contain_text("Item ID")
            page.screenshot(path="/tmp/wowswarm-inventory-tooltip.png", full_page=True)
            box = occupied.bounding_box()
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] - 1)
            page.wait_for_timeout(400)
            expect(tooltip).to_be_visible()
            page.wait_for_timeout(1200)
            expect(tooltip).to_be_visible()
            page.mouse.move(4, 4)
            expect(tooltip).to_be_hidden()
            occupied.focus()
            expect(tooltip).to_be_visible()
            page.keyboard.press("Escape")
            expect(tooltip).to_be_hidden()
            expect(page.locator("#inspector")).to_be_visible()

            page.locator("#tab-button-location").click()
            expect(page.locator("#tab-location")).to_be_visible()
            caption = page.locator("#zone-caption")
            expect(caption).to_have_text("Test Zone · Test Village · 1.9, 2.8")
            expect(page.locator("#zone-map")).to_be_visible()
            pixels = "() => document.getElementById('zone-map').toDataURL()"
            still = page.evaluate(pixels)
            send(99, x=-150, o=1.5)
            expect(caption).to_have_text("Test Zone · Test Village · 1.9, 42.2")
            page.wait_for_timeout(1200)  # let the cursor finish gliding
            assert page.evaluate(pixels) != still, "cursor should move on the zone map"

            page.locator("#tab-button-location").click()
            page.get_by_role("button", name="Whole zone").click()
            expect(page.get_by_role("button", name="Follow")).to_be_visible()

            page.locator("#tab-button-quests").click()
            expect(page.locator("#tab-quests")).to_be_visible()
            expect(page.locator("#viewport")).to_be_hidden()
            expect(page.locator("#minimap-canvas")).to_be_visible()
            expect(page.locator("#quests")).to_contain_text("Kobold Camp Cleanup")
            expect(page.locator("#quests .quest-objective-text")).to_have_text(
                "Kill 10 Kobold Vermin, then return to Marshal McBride."
            )
            expect(page.locator("#quests .quest-objective-label")).to_have_text(
                "Defeat Kobold Vermin"
            )
            expect(page.locator("#quests .quest-progress")).to_have_text("3 / 10")

            page.locator("#quest-search").fill("unknown objective")
            expect(page.locator("#quests")).to_contain_text("No matching quests.")
            page.locator("#quest-search").clear()
            page.locator("#tab-button-travel").click()
            expect(page.locator("#travel-map")).to_be_visible()
            expect(page.locator("#travel-evidence")).to_contain_text("2 recent samples")
            expect(page.locator("#travel-visits")).to_contain_text("Test Zone · Test Village")
            page.locator("#tab-button-stats").click()
            expect(
                page.locator("#character-stats .metric").filter(has_text="Observed deaths")
            ).to_contain_text("3")
            expect(page.locator("#character-stats")).to_contain_text("available character journal")
            page.locator("#tab-button-sheet").click()
            expect(page.locator("#tab-character")).to_be_visible()
            assert details
            page.screenshot(path="/tmp/wowswarm-map-selected.png", full_page=True)
            page.get_by_role("button", name="Close character details").click()
            page.keyboard.press("Control+f")
            expect(page.locator("#search")).to_be_focused()
            page.locator("#search").fill("Synthetic101")
            expect(page.locator("#roster button")).to_have_count(1)
            page.keyboard.press("Enter")
            expect(page.locator("#detail h2")).to_have_text("Synthetic101")
            page.locator("#tab-button-location").click()
            expect(page.locator("#zone-status")).to_contain_text("No zone map here")
            expect(page.locator("#zone-map")).to_be_hidden()
            expect(page.locator("#minimap-status")).to_contain_text("No zone map here")
            page.get_by_role("button", name="Close character details").click()
            page.locator("#toggle-world").click()
            page.get_by_role("button", name="Reset", exact=True).click()
            before = page.locator("#stage").get_attribute("style")
            page.get_by_role("button", name="Zoom in", exact=True).click()
            assert page.locator("#stage").get_attribute("style") != before
            page.get_by_role("button", name="Reset", exact=True).click()
            page.screenshot(path="/tmp/wowswarm-map-overview.png", full_page=True)
            page.set_viewport_size({"width": 390, "height": 844})
            page.get_by_role("button", name="Reset", exact=True).click()
            assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
            page.screenshot(path="/tmp/wowswarm-map-mobile.png", full_page=True)
            expect(page.locator(".pin.stack.stale")).to_be_visible(timeout=9000)
            # Client art mode (exact WorldMapArea frames) through the shipped module.
            exact = page.evaluate("""async () => {
                const {useClientArt, project, WORLD} = await import('/map.js');
                const frame = {left: 1000, right: -1000, top: 500, bottom: -500};
                if (useClientArt([{map: 0, bounds: frame, art: 'x'}])) return 'partial';
                useClientArt([0, 1].map(map => ({map, bounds: frame, art: 'x'})));
                return {world: WORLD.width, center: project({map: 0, position: {x: 0, y: 0}}),
                    nw: project({map: 1, position: {x: 500, y: 1000}}),
                    outside: project({map: 0, position: {x: 501, y: 0}})};
            }""")
            assert exact["world"] == 1480 and exact["outside"] is None
            assert exact["center"] == {"x": 740 + 370, "y": exact["center"]["y"]}
            assert abs(exact["center"]["y"] - 740 * 668 / 1002 / 2) < 1e-9
            assert exact["nw"] == {"x": 0, "y": 0}
            # The trial survives when the last chart entry expired during a long sleep.
            trial_path = dream_dir / "trial.json"
            trial = json.loads(trial_path.read_text())
            trial["phase"] = "dream_review"
            trial["agents"]["222"] = {
                **trial["agents"]["99"],
                "name": "Sleeper",
                "maps": [],
                "review_status": "complete",
            }
            trial_path.write_text(json.dumps(trial))
            page.set_viewport_size({"width": 1400, "height": 980})
            page.locator('#character-list [data-guid="222"]').click(timeout=12000)
            expect(page.locator("#detail")).to_contain_text("Offline")
            expect(page.locator("#agent-dreaming")).to_be_visible()
            expect(page.locator("#agent-dream-status")).to_have_text("Reviewing")
            trial["phase"] = "complete"
            trial["agents"] = {"222": trial["agents"]["222"]}
            trial_path.write_text(json.dumps(trial))
            send(99)
            page.reload()
            expect(page.locator('#character-list [data-guid="99"]')).to_be_visible()
            expect(page.locator('#character-list [data-guid="222"]')).to_have_count(0, timeout=9000)
            expect(page.locator("#fleet-dreaming")).to_be_hidden()
            assert not errors, errors
            print(
                "Browser checks passed: artwork, map projection, clustering, bounded groups, "
                "Ctrl+F, off-map search, character list, Agent journal, LLM feed, skill library, "
                "agent lifecycle, intention and encounter control, selection, "
                "character pane, tabs, inventory grid, icons, tooltips, viewer attach, "
                "zone/subzone, zone map cursor, zoom, mobile, stale state."
            )
        finally:
            browser.close()


if __name__ == "__main__":
    main()
