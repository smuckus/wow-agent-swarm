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

The default view is a large, draggable/zoomable map of Azeroth with compact
character pins. Nearby pins form count badges; select a badge to search its
members, or select a single pin to inspect a character. Group lists and search
results render at most 40 entries at a time; refine the search to reach any
character in a large group. **Ctrl+F** (or **Cmd+F**) focuses the search, which
matches name, class, race, GUID, zone, and subzone. Details stay closed until a
character is selected. Instance maps or missing positions remain searchable and
are counted as off-map; no outdoor location is invented for them.

The bundled continent drawings are by Syrio under CC BY-SA 4.0; the footer links
to the sources and license, with full credits in
`src/wowswarm/dashboard/maps/NOTICE.md`. These are unmodified fan maps that
include later-era geography. Pin placement uses approximate city control points,
not game-map calibration; exact reported coordinates remain in the inspector.
There are no external map requests, Node/npm packages, frontend build steps, or
browser rendering inside the container. JavaScript runs in the viewer's browser.

Select a character to see race, class, gender, level, health/resources, experience,
zone/subzone names, map ID, coordinates/facing and the 20-slot quest log. Quest
IDs, packed objective counters, completion/failure flags and raw expiry values come from update fields
already received by the client. Item totals and objective descriptions are not
inferred. Titles appear only if a quest-capable client has already learned them;
the dashboard never requests quest data from the server. Zero active quests is
shown as an empty log.

When the selected character is controlled by `AgentRunner`, the inspector also
shows bounded agent activity: its goal, current turn and phase, plan and
expectation, the latest decision, the last policy's exit reason/duration/result,
logs and failed actions, plus up to 12 recent client-visible `/say` messages and
mail sends/reads. This is reported by the agent process as part of the same
one-second snapshot. It contains only that agent's own memory and client
journal (R4, R13); credentials, other agents' memories and host files never
enter the payload.

The selected character's details include a compact, scrollable **Agent feed**
with that character's new goal, plan, status, decision, policy-result and
communication entries. The map has no overlay feed and remains unobstructed.
Repeated one-second snapshots are deduplicated; only meaningful changes append
a line. Each in-memory history is bounded to the newest 100 entries, remains
isolated by character, and follows the bottom while the reader is already at
the bottom.

## Cadence and load

- Clients send one full snapshot per second, bounded to 32 KiB. This includes the
  small quest log, avoiding delta resynchronization after dropped reports/restarts.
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
`5875/dbc/AreaTable.dbc`. The reader caches at most 256 small tile records; it
loads no heights or collision meshes. Labels follow outdoor terrain cells, so
building/cave subzones that depend on WMO overrides can differ from the in-game
UI. Missing or incompatible data shows "Zone unavailable" rather than guessing
from a character's saved/login position. No game data is committed to the repo.

The service makes **no game-server requests**: no SQL, SOAP, forced saves, extra
in-game messages, or changes to the world's save interval. Browser tabs add work
only to the dashboard. Game credentials and nearby objects are never reported.

## Settings

| Setting | Default | Purpose |
|---|---|---|
| `WOWSWARM_DASHBOARD_PORT` | `8091` | Host port published by Compose |
| `WOWSWARM_DASHBOARD_URL` | `http://127.0.0.1:8091` | Base URL used by headless clients; empty disables telemetry |
| `WOWSWARM_DASHBOARD_DATA_DIR` | unset outside Compose; `/data` in container | Extracted data root for zone labels |
| `WOWSWARM_BIND_ADDRESS` | `127.0.0.1` | Bind address shared with the other Compose services |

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
uv run pytest tests/unit/test_dashboard.py tests/unit/client/test_telemetry.py -n 0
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
