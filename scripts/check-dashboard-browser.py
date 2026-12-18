#!/usr/bin/env python3
"""Exercise the dashboard on an ephemeral local port with synthetic reports.

    uv run --with playwright python scripts/check-dashboard-browser.py

Requires a Playwright Chromium install. No WoW/networked game access and no Node
build step. This checks the real browser modules rather than a copy of their logic.
"""

import asyncio
import json
import struct
import tempfile
import threading
import urllib.request
from pathlib import Path

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from wowswarm.dashboard.areas import AreaLookup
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
        icons = root / "item-icons"
        icons.mkdir()
        Image.new("RGBA", (64, 64), (170, 125, 55, 255)).save(icons / "jerky.png")
        (icons / "manifest.json").write_text(json.dumps({"9002": "jerky.png"}))
        app.icon_dir = icons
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
            run_browser(address[0], bridge_requests)
        finally:
            stop.set()
            thread.join(5)


def run_browser(base, bridge_requests):
    source = "async def policy(g):\n    return '<example>'\n"

    def send(index, map_id=0, x=-10, o=0, *, running=True):
        report = {
            "guid": str(index),
            "name": f"Synthetic{index:03}",
            "race": "human",
            "class": "warrior",
            "gender": "male",
            "level": 12,
            "map": map_id,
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
            report["agent"] = {
                "goal": "Find the tower",
                "turn": 4,
                "phase": "running_policy" if running else "thinking",
                "updated_at": 1,
                "strategy": {
                    "intent": "Ask the nearby guard",
                    "plan": ["Approach the guard", "Wait for an answer"],
                    "expectation": "The guard describes the route",
                },
                "decision": {
                    "action": "run_policy",
                    "intent": "Ask the nearby guard",
                    "summary": "",
                    "skill": "",
                },
                "last_report": {
                    "reason": "finished",
                    "detail": "",
                    "duration": 1.5,
                    "result": '{"result":"waiting"}',
                    "logs": ["watching the road"],
                    "failed_actions": [{"action": "talk_to", "reason": "out_of_range"}],
                },
                "messages": [
                    {
                        "kind": "say",
                        "from": "Synthetic098",
                        "to": "",
                        "subject": "",
                        "text": "Meet at the tower",
                    }
                ],
            }
            report["inference"] = {
                "active": {
                    "id": 2,
                    "kind": "decision",
                    "model": "test-model",
                    "status": "streaming",
                    "text": '{"action":"run_policy"',
                    "duration_seconds": 1.25,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "finish_reason": "",
                    "error": "",
                    "started_at": 1.0,
                    "updated_at": 2.25,
                },
                "recent": [
                    {
                        "id": 1,
                        "kind": "decision",
                        "model": "test-model",
                        "status": "completed",
                        "text": '{"action":"finish"}',
                        "duration_seconds": 2.5,
                        "prompt_tokens": 100,
                        "completion_tokens": 12,
                        "finish_reason": "stop",
                        "error": "",
                        "started_at": 0.1,
                        "updated_at": 2.6,
                    }
                ],
            }
            report["agent"]["policy_preview"] = {"source": source, "truncated": False}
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
        request = urllib.request.Request(
            base + "/api/telemetry",
            data=json.dumps(report).encode(),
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
            expect(page.locator("#map-empty")).to_be_visible()
            expect(page.locator("#inspector")).to_be_hidden()
            expect(page.locator("#stage img")).to_have_count(2)
            assert page.evaluate(
                "() => [...document.images].every(i => i.complete && i.naturalWidth > 0)"
            )
            assert not details, "details should only be fetched after selection"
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
            expect(page.locator(".pin.stack")).to_have_text("100")
            expect(page.locator("#inspector")).to_be_hidden()
            assert not details
            page.locator(".pin.stack").click()
            expect(page.locator("#group-roster button")).to_have_count(40)
            page.locator("#group-search").fill("Synthetic099")
            page.get_by_role("button", name="Synthetic099", exact=False).click()
            expect(page.locator("#detail h2")).to_have_text("Synthetic099")
            expect(page.locator("#inspector-tabs")).to_be_visible()
            expect(page.locator("#tab-button-character")).to_have_attribute(
                "aria-selected", "true"
            )
            expect(page.locator("#tab-character")).to_be_visible()
            expect(page.locator("#tab-bags")).to_be_hidden()
            expect(page.locator("#tab-character .metric")).to_have_count(4)
            expect(page.locator("#tab-character .character-figure")).to_contain_text("Warrior")
            expect(page.locator("#tab-character .character-figure")).to_contain_text("Human")
            expect(
                page.locator("#tab-character .character-sheet .item-slot.occupied")
            ).to_have_count(1)
            expect(
                page.locator("#tab-character .gear-bottom .item-slot.occupied")
            ).to_have_count(1)
            expect(
                page.locator("#tab-character .character-sheet .item-slot.empty")
            ).to_have_count(18)
            expect(page.locator(".watch-button")).to_be_visible()
            expect(page.locator(".watch-button")).to_have_text("Watch in WoW")
            page.locator(".watch-button").click()
            expect(page.locator(".watch-button")).to_have_text("Watching", timeout=5000)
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
            page.mouse.move(4, 4)
            expect(tooltip).to_be_hidden()

            page.locator("#tab-button-character").focus()
            page.keyboard.press("ArrowRight")
            expect(page.locator("#tab-button-bags")).to_be_focused()
            expect(page.locator("#tab-button-bags")).to_have_attribute("aria-selected", "true")
            expect(page.locator("#tab-bags")).to_be_visible()
            expect(page.locator("#tab-character")).to_be_hidden()

            inventory = page.locator("#inventory-panel")
            expect(inventory).to_be_visible()
            expect(inventory.locator(".bag-grid").first.locator(".item-slot.occupied")).to_have_count(1)
            expect(inventory.locator(".bag-grid").first.locator(".item-count")).to_have_text("3")
            expect(inventory.locator(".bag-grid").nth(1).locator(".item-slot.occupied")).to_have_count(1)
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
            page.locator("#selected-agent-feed").evaluate(
                "feed => feed.dispatchEvent(new Event('scroll'))"
            )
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

            page.locator("#tab-button-agent").click()
            expect(page.locator("#tab-agent")).to_be_visible()
            expect(page.locator("#agent-panel")).to_contain_text("Find the tower")
            expect(page.locator("#agent-panel")).to_contain_text("talk_to: out_of_range")
            expect(page.locator("#selected-agent-feed")).to_be_visible()
            expect(page.locator("#selected-agent-feed")).to_contain_text("Goal: Find the tower")
            expect(page.locator("#selected-agent-feed")).to_contain_text("run_policy")
            assert (
                page.locator("#selected-agent-feed").evaluate(
                    "node => getComputedStyle(node).overflowY"
                )
                == "auto"
            )
            assert page.locator("#activity-feed").count() == 0
            policy = page.locator("#policy-preview")
            expect(policy.locator("code")).to_be_hidden()
            policy.locator("summary").click()
            expect(policy.locator("code")).to_have_text(source)
            assert policy.locator("code").text_content() == source
            send(99, x=-150, o=1.5, running=False)
            expect(policy.locator("summary")).to_have_text("Last policy")
            expect(policy.locator("code")).to_be_visible()
            assert policy.locator("code").text_content() == source

            page.locator("#tab-button-inference").click()
            expect(page.locator("#tab-inference")).to_be_visible()
            expect(page.locator("#tab-inference .inference-live")).to_be_visible()
            expect(page.locator("#inference-stream")).to_contain_text('"action":"run_policy"')
            expect(page.locator(".inference-history-item")).to_have_count(1)
            page.locator(".inference-history-item summary").click()
            expect(page.locator(".inference-history-text")).to_contain_text('"action":"finish"')

            page.locator("#tab-button-location").click()
            page.get_by_role("button", name="Whole zone").click()
            expect(page.get_by_role("button", name="Follow")).to_be_visible()

            page.locator("#tab-button-quests").click()
            expect(page.locator("#tab-quests")).to_be_visible()
            expect(page.locator("#quests")).to_contain_text("Kobold Camp Cleanup")
            expect(page.locator("#quests .quest-objective-text")).to_have_text(
                "Kill 10 Kobold Vermin, then return to Marshal McBride."
            )
            expect(page.locator("#quests .quest-objective-label")).to_have_text(
                "Defeat Kobold Vermin"
            )
            expect(page.locator("#quests .quest-progress")).to_have_text("3 / 10")

            page.locator("#tab-button-character").click()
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
            expect(page.locator("#tab-button-agent")).to_be_hidden()
            expect(page.locator("#tab-button-inference")).to_be_hidden()
            page.locator("#tab-button-location").click()
            expect(page.locator("#zone-status")).to_contain_text("No zone map here")
            expect(page.locator("#zone-map")).to_be_hidden()
            page.get_by_role("button", name="Close character details").click()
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
            assert not errors, errors
            print(
                "Browser checks passed: artwork, map projection, clustering, bounded groups, "
                "Ctrl+F, off-map search, selection, character pane, tabs, inventory grid, "
                "icons, tooltips, viewer attach, "
                "zone/subzone, zone map cursor, zoom, mobile, stale state."
            )
        finally:
            browser.close()


if __name__ == "__main__":
    main()
