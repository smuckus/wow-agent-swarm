# Character dashboard

Open [localhost:8091](http://localhost:8091) after `scripts/server up`.
Your browser renders the UI; the container serves static files and caches client
reports in memory. It runs no browser, database, or graphical environment.

To build/start only this service without touching a running WoW server:

```bash
scripts/server compose up -d --build --no-deps dashboard
```

If the viewer bridge is already running, use the viewer overlay for the
dashboard-only redeploy so **Watch in WoW** stays available:

```bash
scripts/server viewer up -d --build --no-deps --wait dashboard
```

The dashboard lists **reporting headless clients**, not every account or character
in the game database. An agent runtime publishes telemetry explicitly through
`wowswarm.runtime.AgentTelemetry`; entering the world does not start background
reporting. Regular WoW clients do not report; the optional viewer bridge is
separate from telemetry ingestion.

When the optional [graphical viewer](viewer.md) overlay is running, selecting a
reporting character also offers a **Watch in WoW** button. The dashboard forwards
`POST /api/viewer/attach` to the viewer bridge and shows its current attach state;
the dashboard container itself never opens a game session.

The dashboard opens the first reporting character. Use the desktop roster or
**Ctrl+F** (**Cmd+F** on macOS) to switch by name, class, race, GUID, zone, or
subzone. The roster shows each character's level, zone, and reporting state.
On narrow screens, use the header search. **World map** opens the draggable
fleet map. Select a pin to inspect an agent, or a count badge to search the
characters near that pin. Instance characters and characters without positions
are still searchable.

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

The character workspace has two sections. Both share the minimap, which opens
the larger **Location** page.

| Agent page | What it shows |
|---|---|
| Lifecycle | The Plan → Act → Observe loop, current work and recent activity, with separate learning and candidate-trial states |
| Planner | Live and historical calls, action results, arguments, prompts and response JSON, with search and outcome filters |
| Learner | Recent episodes with trigger, status, observed evidence, strategy, and candidate revision, plus map-search evidence when available |
| Lessons & memory | Reflected strategies with journal references, learning-trial evidence, and searchable world facts |
| Skills | A paginated catalog with starter and authored revisions, inputs, trial comparisons, outcomes, and fallback information |

| Character page | What it shows |
|---|---|
| Sheet | Health, resources, XP, and equipped gear |
| Inventory | Backpack and equipped bags, with item search and tooltips |
| Quests | Searchable quest objectives, progress, and completion status |
| Location | Current position, heading, and zone map |
| Travel | Recent sampled route and areas crossed. The route breaks at teleports and relogs |
| Stats | Observed deaths, spirit releases, resurrections, quest rewards, XP events, and exploration flags |

Use the arrow keys, Home, or End within a tab row. Pause the live Planner feed
to hold a call open while the agent runs. **History** searches the retained
calls. The quest log uses client-received objectives and observed inventory to
show progress. Travel and activity counters come from the character journal
when the runtime reports it. The dashboard displays unavailable values when
it has no history. Deaths count recorded transitions to zero health for the
character. They are separate from spirit releases and may miss deaths outside
the recorded journal.

## Inventory and item icons

The Sheet page arranges the 19 observed equipment slots around the character
figure, separating armor slots on either side from the three weapon slots below.
The Inventory page shows the 16-slot backpack and each equipped bag observed in slots
19–22. Occupancy comes from the client's player and container update fields;
stack counts come from each item's observed stack field. The client resolves an
observed item's name, quality, item
type, level requirements and display ID with the normal
`CMSG_ITEM_QUERY_SINGLE` request and caches the server's response. The dashboard
itself makes no game-server requests. Hovering or focusing an occupied slot opens
a tooltip with its name, quality, type, location, quantity, levels when nonzero,
and item ID.

Real 64×64 item and ability icons can be extracted from the user's own 1.12.1 client:

```bash
scripts/server item-icons
```

This reads the stock MPQ copies used by `scripts/server zone-art`. Client art
stays outside the repository in `$WOWSWARM_DATA_DIR/dashboard/item-icons`
and mounts read-only (R24). The dashboard serves only images listed in the
extracted manifests. Restart the dashboard after extraction to reload them.

Inventory icons use item display IDs from `ItemDisplayInfo.dbc` and fall back
to category icons. The OBS combat overlay shows a small icon beside the
selected ability. It matches the exact spell name and rank using `Spell.dbc`,
`SpellIcon.dbc` and `SkillLineAbility.dbc`. Autoattack uses a sword. Movement,
missing icons and ambiguous matches stay text-only.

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

## Cadence and load

- Clients send one full snapshot per second, bounded to 32 KiB. This includes the
  small quest log and observed inventory layout, avoiding delta resynchronization
  after dropped reports/restarts. If long item metadata would exceed 32 KiB, the
  publisher shortens display labels first and keeps slot structure, quality and
  icon display IDs intact. Runtime reports also carry bounded journal summaries
  and the active/recent LLM feed; those are compacted before optional inventory
  details are removed.
- Reporting uses asynchronous I/O and a 0.5s total timeout. Failures are dropped;
  there is no retry backlog or gameplay dependency on the service. Journal replay for\n  character history runs in bounded batches off the game loop.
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
only to the dashboard. Game credentials, raw packet payloads and non-/say chat
are never reported; journal summaries may include names involved in the agent's
player-visible actions.

## Settings

| Setting | Default | Purpose |
|---|---|---|
| `WOWSWARM_DASHBOARD_PORT` | `8091` | Host port published by Compose |
| `WOWSWARM_DASHBOARD_URL` | `http://127.0.0.1:8091` | Explicit telemetry publisher target; empty disables publishing |
| `WOWSWARM_DASHBOARD_DATA_DIR` | unset outside Compose; `/data` in container | Extracted data root for zone labels |
| `WOWSWARM_DASHBOARD_ART_DIR` | `<data dir>/zone-art` | Map art from `scripts/server zone-art` |
| `WOWSWARM_DASHBOARD_ICON_DIR` | `<data dir>/item-icons` | Item icons from `scripts/server item-icons` |
| `WOWSWARM_BIND_ADDRESS` | `127.0.0.1` | Bind address shared with the other Compose services |
| `WOWSWARM_VIEWER_URL` | unset | Optional internal viewer-bridge URL set by the viewer overlay |
| `WOWSWARM_VIEWER_TOKEN` | empty | Bearer token forwarded to the viewer bridge |

Clients running inside the Compose network can use `http://dashboard:8091`.
If changing the published port, also set the client URL. Clients outside Docker
need an address they can reach. A runtime attaches `AgentTelemetry` to its live
client and planner backend, then schedules its explicit publish loop:

```python
import asyncio

from wowswarm.runtime import AgentTelemetry

telemetry = AgentTelemetry().attach(client)
planner_backend = telemetry.wrap_backend(planner_backend, kind="planner")
publisher = asyncio.create_task(telemetry.publish_loop(client, settings.dashboard_url))
```

`PlannerWakeups(..., telemetry=telemetry)` performs the backend wrapping
automatically. Call `wrap_backend` directly for another runtime model role.

Each report combines the normal character observation with a bounded
`journal` list and the active/recent `llm` calls from
`InferenceStreamBackend`. Journal entries contain only player-visible,
high-signal summaries; raw packet payloads, credentials and non-/say chat are
excluded. The transport may trim older entries, long text and optional inventory
details to keep each report under 32 KiB.

Like the other local services, this dashboard assumes a trusted local machine.
There is no authentication; don't expose its port to an untrusted network.
The container runs without root privileges, filesystem writes, or writable data mounts.

## Local verification without WoW

```bash
uv run python -m wowswarm.dashboard
uv run pytest tests/unit/test_runtime_telemetry.py tests/unit/test_dashboard.py \
  tests/unit/client/test_telemetry.py -n 0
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
