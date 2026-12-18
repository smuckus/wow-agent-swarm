# Character dashboard

Open [localhost:8091](http://localhost:8091) after `scripts/server up`.
Your browser renders the UI; the container serves static files and caches client
reports in memory. It runs no browser, database, or graphical environment.

To build/start only this service without touching a running WoW server:

```bash
scripts/server compose up -d --build --no-deps dashboard
```

The dashboard lists **reporting headless clients**, not every account or character
in the game database. Clients report automatically after entering the world when
created with the default `ServerSettings`. Existing client processes must restart
to pick up this code. Regular WoW clients do not report; an addon bridge is a
separate follow-up.

When the optional [graphical viewer](viewer.md) overlay is running, selecting a
reporting character also offers a **Watch in WoW** button. The dashboard forwards
`POST /api/viewer/attach` to the viewer bridge and shows its current attach state;
the dashboard container itself never opens a game session.

The default view is a large, draggable/zoomable map of Azeroth with compact
character pins. Nearby pins form count badges; select a badge to search its
members, or select a single pin to inspect a character. Group lists and search
results render at most 40 entries at a time; refine the search to reach any
character in a large group. **Ctrl+F** (or **Cmd+F**) focuses the search, which
matches name, class, race, GUID, zone, and subzone. Details stay closed until a
character is selected. Instance maps or missing positions remain searchable and
are counted as off-map; no outdoor location is invented for them.

## Map art from your client

The world and zone maps look best with the art from your own 1.12.1 client:

```bash
scripts/server zone-art
```

This reads the MPQs that `scripts/server extract` already copied to
`$WOWSWARM_DATA_DIR/mangosd/client-data/Data` and writes one 1002×668 JPEG per
zone and continent (51 files, ~11 MB, about 20 seconds) to
`$WOWSWARM_DATA_DIR/dashboard/zone-art`. Zone maps are composed fully explored:
the base tiles plus every `WorldMapOverlay.dbc` region. Only the stock
`patch.MPQ`, `interface.MPQ` and `dbc.MPQ` are read; custom `patch-N.MPQ` files are
ignored. The tools (`mpyq`, Pillow) are fetched by `uv run --with` for this step
only; the dashboard image is unchanged. Restart the dashboard afterwards.

This art is client data: it stays in your private data directory, mounted
read-only, and must never be committed or published (REQUIREMENTS.md R24). The
dashboard serves only `<map>-<area>.jpg` files from that folder.

With the art, the world map shows both continents as in-game and projects pins
exactly through each continent's `WorldMapArea.dbc` frame. Without it (a fresh
checkout, CI, or before running the step), the dashboard falls back to bundled
fan drawings by Syrio under CC BY-SA 4.0. The footer then links to the sources
and license, with full credits in `src/wowswarm/dashboard/maps/NOTICE.md`. Those
are unmodified fan maps that include later-era geography, so their pins use
approximate city control points. In both modes, there are no external map
requests, Node/npm packages, frontend build steps, or browser rendering inside
the container. JavaScript runs in the viewer's browser.

Select a character to open a tabbed inspector: **Character** shows health,
resources, experience, active quest count and a paper-doll gear pane around a
class-colored figure; **Bags** shows the backpack and equipped bag grids;
**Location** shows the zone map with the character's cursor; **Agent** appears
when agent activity is reported; **Inference** appears for agent-controlled
characters and streams the model output currently being generated; and **Quests**
shows the 20-slot quest log.
Tabs support click and keyboard navigation (arrow keys, Home and End). For
active quests, the client requests the quest template with the normal
`CMSG_QUEST_QUERY` packet. **Quests** renders the received objective text and
per-target `current / required` rows like the in-game journal, hiding unused
packed counter slots. Quest IDs, kill progress counters, completion/failure flags
and raw expiry values come from update fields already received by the client.
When the server leaves an item objective's counter at zero, the client derives
that row's progress from observed bag stacks and marks the quest complete once
all kill and item requirements are satisfied. The dashboard never requests quest
data from the server. Zero active quests is shown as an empty log.

## Live inference stream

When an agent uses the OpenAI-compatible inference backend, the client request
uses server-sent streaming. A bounded wrapper records the accumulated generated
text, model name, call kind, elapsed time and token usage when supplied by the
server. The **Inference** tab shows the active generation as it arrives through
the normal telemetry snapshots and keeps the latest four completed or failed
generations below it. Prompt text, credentials and API keys are not sent; only
the model's generated output and bounded call metadata are included. A backend
that does not support streaming still records completed calls, while the active
token view remains empty until the next streaming-capable call.

## Inventory and item icons

The Character tab arranges the 19 observed equipment slots around the character
figure, separating armor slots on either side from the three weapon slots below.
The Bags tab shows the 16-slot backpack and each equipped bag observed in slots
19–22. Occupancy comes from the client's player and container update fields;
stack counts come from each item's observed stack field. The client resolves an
observed item's name, quality, item
type, level requirements and display ID with the normal
`CMSG_ITEM_QUERY_SINGLE` request and caches the server's response. The dashboard
itself makes no game-server requests. Hovering or focusing an occupied slot opens
a tooltip with its name, quality, type, location, quantity, levels when nonzero,
and item ID.

Real 64×64 item icons can be extracted from the user's own 1.12.1 client:

```bash
scripts/server item-icons
```

This reads `ItemDisplayInfo.dbc` and the stock BLP icons from the same private
MPQ copies used by `scripts/server zone-art`, writing WebP files and a
display-ID manifest (about 2,200 icons, ~9 MB, ~25 seconds) to
`$WOWSWARM_DATA_DIR/dashboard/item-icons`. These are client assets: they stay
outside the repository, are mounted read-only, and are never published
(REQUIREMENTS.md R24). The dashboard serves only display IDs present in the
manifest. Without extracted icons, or for the few stock icon names absent from
the client archives, the UI draws a compact category icon instead.

## Zone map

The inspector shows the selected character's zone, framed by `WorldMapArea.dbc`
exactly like the in-game zone map: the client's art when `scripts/server zone-art`
has been run, otherwise a schematic. An arrow marks the character and points along
its reported facing; it glides between one-second reports, leaves a short dotted
trail, and snaps instead of gliding across jumps over 150 yards. **Follow**
(default) centers on the character about 1,300 yards across, never enlarging
client art past 1.5× its own pixels; **Whole zone** shows the full frame. The
caption gives zone/subzone and in-game style percentage coordinates; hovering the
map shows raw world coordinates.

The schematic is drawn from the same extracted terrain area cells used for zone
labels (about 33 yards per cell): named subzones are tinted and labeled, the
zone's border is drawn heavier, and neighboring zones appear in grey. It has no
terrain shading, roads or buildings, and city/cave interiors follow outdoor
terrain cells. Instances, the sea, and zones without a world-map frame show a
short note instead. The browser fetches each zone once
(`GET /api/zones/<map>/<zone>`); the dashboard caches up to 16 sampled zones (at
most 320 columns, ~55 KB for The Barrens).

When the selected character is controlled by `AgentRunner`, the inspector also
shows bounded agent activity below the zone map: its goal, current turn and
phase, plan and expectation, the latest decision, the last policy's exit
reason/duration/result, logs and failed actions. Expand **Running policy** to
read the source currently executing, including the source of a saved skill.
After execution it stays available under **Last policy**, and an open preview
stays open. Previews show up to 6,000 characters and may be omitted from large
telemetry reports. A dedicated, scrollable **Long-term reasoning** journal shows
each completed reflection turn with its summary, diagnosis, concrete next test,
model-call count, memory writes, strategy update and duration. The same events
also appear in the **Agent feed**, and an in-progress reflection is indicated by
the `long term reasoning` phase badge and journal status. The inspector pane is
wider on desktop so these logs are easier to read, with independently scrolling
journal and feed areas. A compact, scrollable **Agent
feed** contains that character's new goal, plan, status, decision,
policy-result and communication entries. Repeated one-second snapshots are
deduplicated; only meaningful changes append a line. Each in-memory history is
bounded to the newest 100 entries, remains isolated by character, and follows
the bottom while the reader is already at the bottom. This data comes only from
the agent's own memory and client journal (R4, R13); credentials, other agents'
memories and host files never enter the payload. The map has no overlay feed and
remains unobstructed.

## Cadence and load

- Clients send one full snapshot per second, bounded to 32 KiB. This includes the
  small quest log and observed inventory layout, avoiding delta resynchronization
  after dropped reports/restarts. If long item metadata would exceed 32 KiB, the
  publisher shortens display labels first and keeps slot structure, quality and
  icon display IDs intact.
- Reporting uses asynchronous I/O and a 0.5s total timeout. Failures are dropped;
  there is no retry backlog, worker thread, or gameplay dependency on the service.
- Visible browser tabs poll the cached roster and selected character once per
  second, without overlapping poll cycles. Hidden tabs stop fetching. Independent
  reporting/poll phases mean changes typically appear in about 1–2 seconds, plus
  network delay; this is not a guaranteed one-second end-to-end deadline.
- Freshness uses the dashboard's receipt clock, not the client's clock. Characters
  are marked **stale after 5s** and removed after **120s** without a report. This
  indicates reporting status, not authoritative game login status. Restarting the
  dashboard clears its cache; active clients repopulate it on their next report.
- One event loop holds at most 1,000 characters and processes at most 32 concurrent
  connections. HTTP headers are limited to 8 KiB and requests to 3s. Compose caps
  the container at 128 MiB and 0.25 CPU. These are guardrails, not a measured load
  guarantee for a 1,000-character swarm.

Zone and subzone labels are resolved inside the dashboard from each reported
map/coordinate using read-only mounts of the extracted `maps/` area sections and
`5875/dbc/AreaTable.dbc`, plus `WorldMapArea.dbc` for zone-map frames. The reader
caches at most 256 small tile records; it loads no heights or collision meshes.
Labels follow outdoor terrain cells, so building/cave subzones that depend on WMO
overrides can differ from the in-game UI. Missing or incompatible data shows "Zone
unavailable" rather than guessing from a character's saved/login position. No game
data is committed to the repo.

The service makes **no game-server requests**: no SQL, SOAP, forced saves, extra
in-game messages, or changes to the world's save interval. Browser tabs add work
only to the dashboard. Game credentials and nearby objects are never reported.

## Settings

| Setting | Default | Purpose |
|---|---|---|
| `WOWSWARM_DASHBOARD_PORT` | `8091` | Host port published by Compose |
| `WOWSWARM_DASHBOARD_URL` | `http://127.0.0.1:8091` | Base URL used by headless clients; empty disables telemetry |
| `WOWSWARM_DASHBOARD_DATA_DIR` | unset outside Compose; `/data` in container | Extracted data root for zone labels |
| `WOWSWARM_DASHBOARD_ART_DIR` | `<data dir>/zone-art` | Map art from `scripts/server zone-art` |
| `WOWSWARM_DASHBOARD_ICON_DIR` | `<data dir>/item-icons` | Item icons from `scripts/server item-icons` |
| `WOWSWARM_BIND_ADDRESS` | `127.0.0.1` | Bind address shared with the other Compose services |
| `WOWSWARM_VIEWER_URL` | unset | Optional internal viewer-bridge URL set by the viewer overlay |
| `WOWSWARM_VIEWER_TOKEN` | empty | Bearer token forwarded to the viewer bridge |

Clients running inside the Compose network can use `http://dashboard:8091`.
If changing the published port, also set the client URL. Clients outside Docker
need an address they can reach. `ServerSettings(dashboard_url=None)` disables
reporting for an individual client.

Like the other local services, this dashboard assumes a trusted local machine.
There is no authentication; don't expose its port to an untrusted network.
The container runs without root privileges, filesystem writes, or writable data mounts.

## Local verification without WoW

```bash
uv run python -m wowswarm.dashboard
uv run pytest tests/unit/test_dashboard.py tests/unit/client/test_telemetry.py tests/unit/client/test_items.py -n 0
```

These tests use synthetic client state and ephemeral HTTP ports. They never log
in to WoW, issue GM commands, or access its databases.

Browser checks are optional development tooling, separate from the zero-build
runtime. They use an isolated ephemeral server and never add sample data to the
running dashboard:

```bash
uv run --with playwright python -m playwright install chromium
uv run --with playwright python scripts/check-dashboard-browser.py
```
