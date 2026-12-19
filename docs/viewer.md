# Graphical viewer

The viewer lets a human watch agents in a normal WoW 1.12.1 client without
joining the agent's session. A dedicated invisible GM client renders the game;
a small addon steers its spectator camera. A second, headless GM session runs in
the `viewer-bridge` container and relays attach requests received from the
dashboard.

```text
Dashboard "Watch in WoW" button
        |  POST /api/viewer/attach
        v
Dashboard proxy -> viewer-bridge container -> private in-game channel
                                                   |  WSV1:VIEW:<seq>:<agent>
                                                   v
                                          WoW.exe + WowSwarmViewer addon
                                                   |  .gm visible off
                                                   |  .goname <agent>
                                                   |  TargetByName(agent)
                                                   |  .gm setview
                                                   v
                                          rendered game camera
```

The viewer and bridge are both invisible GM characters in the same faction. The
agent never sees them. The bridge does not join a party with the viewer, so the
viewer can still use `.goname` to enter an agent's dungeon instance.

## Prerequisites

- The game server and dashboard from `scripts/server up`.
- A private WoW 1.12.1 client directory mounted read-only into the bridge for the
  login integrity proof.
- Two dedicated GM level 2 accounts: one for the graphical viewer character and
  one for the headless bridge. Do not use the SOAP administrator account.

Create the accounts:

```bash
scripts/server gm account create VIEWERGM change-me
scripts/server gm account set gmlevel VIEWERGM 2
scripts/server gm account create VIEWERBRIDGE change-me
scripts/server gm account set gmlevel VIEWERBRIDGE 2
```

Create and log in the graphical viewer character once, run `.gm visible off`,
and log out. VMaNGOS persists that flag, so later logins start invisible and no
agent can temporarily see the observer. Do the same for the bridge character if
you do not want its first automatic creation to happen while agents are nearby.

The graphical viewer character's faction must match the bridge. The bridge
defaults to a human (Alliance) character. Set `WOWSWARM_VIEWER_BRIDGE_RACE` to
`orc`, `undead`, `tauren`, or `troll` for a Horde viewer.

## Install the addon

Copy the checked-in addon into the private client's `Interface/AddOns` folder
and enable it on the character screen:

```bash
cp -R client-addons/WowSwarmViewer "$WOWSWARM_CLIENT_DIR/Interface/AddOns/"
```

The addon:

- joins the configured private channel (`WowSwarmViewer` by default);
- sends `.gm visible off` after login;
- accepts `WSV1:VIEW:<seq>:<agent>` messages from the bridge;
- runs `.goname <agent>`, waits for `TargetByName(agent, true)`, then runs
  `.gm setview`;
- sends acknowledgement and heartbeat messages back to the bridge;
- suppresses the private control lines in the viewer's chat frame.

The 1.12.1 API supports hidden addon messages on party, raid, guild, officer,
and battleground channels, but not on custom channels. The viewer therefore
uses ordinary messages on a private custom channel and filters them locally.
Use a less predictable channel name if other players share the server; set
`WOWSWARM_VIEWER_CHANNEL` in `.env` and run `/wsv channel <name>` in the viewer
client with the same value.

Useful in-client commands:

| Command | Effect |
|---|---|
| `/wsv` | Show command help |
| `/wsv view <agent>` | Manually attach the camera to an agent |
| `/wsv channel <name>` | Switch the private control channel |
| `/wsv init` or `/wsv hide` | Submit `.gm visible off` |
| `/wsv status` | Show the joined channel and current attach state |

## Configure and run

Add the bridge credentials and viewer settings to `.env`:

```dotenv
WOWSWARM_VIEWER_BRIDGE_ACCOUNT=VIEWERBRIDGE
WOWSWARM_VIEWER_BRIDGE_PASSWORD=use-a-private-bridge-password
WOWSWARM_VIEWER_BRIDGE_CHARACTER=Viewerbridge
WOWSWARM_VIEWER_TOKEN=use-a-long-random-private-token
WOWSWARM_VIEWER_CHANNEL=WowSwarmViewer
WOWSWARM_VIEWER_BRIDGE_RACE=human
```

Start the optional overlay:

```bash
scripts/server viewer up -d --build --wait dashboard viewer-bridge
```

`scripts/server all` is an alias for the same viewer overlay so the dashboard
keeps the viewer wiring:

```bash
scripts/server all up -d --build --wait dashboard viewer-bridge
```

Open the dashboard at [localhost:8091](http://localhost:8091), select a reporting
character and use **Watch in WoW**. The button shows **Attaching…** until the
addon acknowledges `.gm setview`, then **Watching** while the camera follows that
agent. A different selected character can be attached with the same button.

The bridge follows the selected agent across map and instance changes by
watching the dashboard roster. It reattaches automatically when the viewer
rejoins the channel or the agent returns after a disconnect. The bridge accepts
only character names present in the current non-stale dashboard roster and
rejects arbitrary commands.

## Watch live tests

Log into the invisible GM viewer with the addon enabled. Select a live
pytest scenario and run it with `--watch-scenario -n 0 -s`. For example:

```bash
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --watch-scenario -n 0 -s \
  tests/server/test_m2_quests.py::test_northshire_delivery_baseline
```

The test publishes its disposable characters to the dashboard, attaches the
camera to the first one, and waits for the addon to acknowledge the attach.
The terminal prints the character name and gives you ten seconds before the
gameplay starts. You can switch to another reporting character in the
dashboard during a multi-character test. For long scenarios, also pass
`--long-scenarios`. If the viewer is offline, the scenario prints a warning and
continues so headless runs still execute. When a watched scenario crosses a
loading screen, the harness republishes the character and explicitly requests
another attach after the map change so the camera follows the character into
the new map.

Use these selectors with the same command:

| Scenario | Pytest selector |
| --- | --- |
| Northshire delivery | `tests/server/test_m2_quests.py::test_northshire_delivery_baseline` |
| Sarkoth combat and loot | `tests/server/test_m2_quests.py::test_sarkoth_single_kill_baseline` |
| In-person rendezvous | `tests/server/test_m2_parties.py::test_northshire_rendezvous_baseline` |
| Vendor purchase, sale, and buyback | `tests/server/test_m2_vendor.py` |
| Mailbox delivery and read | `tests/server/test_m2_mail.py::test_text_mail_is_delivered_read_and_deleted` |
| Readable landmarks | `tests/server/test_m2_readable_objects.py` with `--long-scenarios` |
| Hearthstone bind and teleport | `tests/server/test_m2_hearthstone.py` |
| Discovered flight to Sentinel Hill | `tests/server/test_m2_flight_paths.py` with `--long-scenarios` |
| Professions and crafting | `tests/server/test_m2_professions.py` with `--long-scenarios` |
| Stockades portal traversal | `tests/server/test_m2_portals.py` with `--long-scenarios` |
| Menethil to Auberdine by ship | `tests/server/test_m2_transports.py` with `--long-scenarios` |
| Ironforge to Stormwind by tram | `tests/server/test_m2_deeprun_tram.py` with `--long-scenarios` |
| Discovered travel and Hearthstone | `tests/server/test_m2_travel_graph.py` with `--long-scenarios` |
| Five-route road travel | `tests/server/test_m2_road_travel.py` with `--long-scenarios` |
| Combat, retreat, and recovery | `tests/server/test_m2_combat_recovery.py` with `--long-scenarios` |
| Game-manual rule verification | `tests/server/test_m2_game_manual.py` with `--long-scenarios` |
| The Stolen Journal | `tests/server/test_stolen_journal.py` with `--long-scenarios` |

## HTTP API

The dashboard exposes:

- `GET /api/viewer` — configured/reachable state and the bridge's current status.
- `POST /api/viewer/attach` — JSON `{"guid":"42"}` or `{"agent":"Name"}`;
  forwards the validated request to the bridge.

The bridge's own endpoint is internal to Compose:

```text
GET  /api/view
POST /api/view     Authorization: Bearer <WOWSWARM_VIEWER_TOKEN>
GET  /healthz
```

For direct local development, run the bridge without Compose after exporting the
same environment variables:

```bash
uv run wowswarm viewer run
```

## Limits and operation

- One bridge drives one graphical viewer client and one camera at a time.
  Multiple simultaneous viewers need one bridge/viewer pair each, or a shared
  control session with several graphical clients.
- The GM camera shows the public world around the agent. It cannot show the
  target's private inventory, quest log, mail, loot window or spellbook; use the
  normal dashboard for those observations.
- GMs can see hidden or stealthed units that the agent's client may not see, so
  this is a spectator view rather than an exact copy of the agent's client.
- The private channel is scoped to the bridge and viewer's faction. Control
  messages are ordinary custom-channel text hidden by the addon, so choose a
  non-obvious channel name and keep the channel private.
- The bridge and viewer sessions add two extra WoW connections. Keep them
  private and do not include either in an agent party.
- A GM level 2 account is sufficient for `.gm visible off`, `.goname`, and
  `.gm setview`. The bridge refuses to remain connected if it
  cannot verify GM mode after sending `.gm visible off`.

## Troubleshooting

```bash
scripts/server viewer logs -f viewer-bridge
```

- **Button is absent:** the dashboard was started without `WOWSWARM_VIEWER_URL`;
  start it through `scripts/server viewer`.
- **Viewer offline:** the bridge container is not reachable. Check the bridge log
  and its health status (`scripts/server viewer ps`).
- **Request stays Attaching…:** check `/wsv status` in the game client, confirm
  both characters are in the same faction, and confirm the bridge and addon use
  the same channel name.
- **Bridge log says GM level 2 is required:** run
  `scripts/server gm account set gmlevel VIEWERBRIDGE 2` and restart the overlay.

Local checks:

```bash
uv run pytest tests/unit/test_viewer_bridge.py tests/unit/test_dashboard.py -n 0
```
