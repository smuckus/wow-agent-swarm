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
                                                   |  reset camera to viewer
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
- A separate graphical WoW client window for the viewer. Keep it signed in on a
  host that will not sleep or lock the desktop while you are watching.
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
- announces itself after login, `/reload` and channel changes;
- resets the camera to the viewer before running `.goname <agent>`, retries the
  teleport while the agent is changing maps, waits for
  `TargetByName(agent, true)`, then runs `.gm setview`;
- verifies the selected target every five seconds and restores `.gm setview` or
  reacquires the agent if the camera was dropped;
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
| `/wsv` or `/wsv list` | Open the connected-agent list |
| `/wsv help` | Show command help |
| `/wsv view <agent>` | Manually attach the camera to an agent |
| `/wsv detach` | Return to your own camera and clear the dashboard's active watch request |
| `/wsv orbit` | Pause heading follow so you can rotate the spectator camera freely |
| `/wsv behind` | Resume heading follow using the current camera angle as the starting angle |
| `/wsv channel <name>` | Switch the private control channel |
| `/wsv init` or `/wsv hide` | Submit `.gm visible off` |
| `/wsv status` | Show the joined channel and current attach state |

The list shows agents currently reporting to the dashboard. It refreshes while
open. Click an agent to attach, use **Previous** and **Next** to change pages,
or use **Detach** to return to your own camera. A watch started from the list
also appears on the dashboard. The list requires the updated addon and viewer bridge.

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

The bridge sends changes to the watched agent's heading to the addon. The addon
rotates the camera by the same amount from its starting angle. To align it behind
the agent, use `/wsv orbit`, rotate the camera behind the agent, and use
`/wsv behind`. A new attachment starts from the camera angle at that attachment.

On the viewer host, open the dashboard at `http://127.0.0.1:8091`, choose
**Watch in WoW**, and use the orbit, tilt, and zoom buttons. Orbit pauses heading
follow while you adjust the angle. **Recenter** restores the standard third-person
view, aligns it behind the agent, and resumes heading follow. The camera stays
attached through telemetry gaps shorter than eight seconds. The LAN gateway
continues to serve the video to other devices.
For a custom bridge character, run `/wsv bridge <name>` once in the viewer client.

### Windows session helper

Start the helper and reconnect monitor from WSL, then approve one Windows prompt
for the interactive session.

```bash
python3 scripts/solocraft-reconnect.py --start-helper
```

Use `scripts/solocraft-viewer-helper.ps1` with `-Action status`, `-Action enter-world`,
`-Action reload-ui`, or `-Action stop` for manual requests. The helper accepts those actions from the
same Windows user and session over a local-only named pipe. Before an input action,
it checks the foreground window against the exact SoloCraft executable path. For
`enter-world`, first verify Gammy is selected on the character screen. The helper
checks the selection highlight and button before clicking. Keep the SoloCraft window
in the foreground for automatic recovery and keepalive. Camera adjustments still use
the local dashboard.

The helper refuses startup while Battle.net is open, checks before sending input,
and exits when its 250 ms Windows process check detects Battle.net. The reconnect
monitor also exits when the helper ends. Windows process detection can briefly lag
behind the launch of Battle.net. Start a new helper session to resume recovery.

The monitor sends the foreground keepalive while the bridge sees the viewer in
world. It reenters Gammy from the verified character selection or signs in from
the verified login form using the dedicated credentials in `.env`. It pauses the
LAN relay before sending a password and restores playback when sign-in returns.
Run one reconnect monitor per WSL user.

The `login` action reads the graphical viewer’s password from standard input and
accepts it only on the SoloCraft login screen. Pause the LAN relay before invoking
it. It submits the dedicated viewer login and waits for the expected character
selection before clicking **Enter World**. Pass the password through standard input
so it stays out of the command line and terminal output.

The bridge follows the selected agent across map and instance changes by
watching the dashboard roster. It waits through long loading screens and retries
a transient attachment timeout with a fresh request. When a watched agent stops
reporting, the camera returns to the viewer. It reattaches when the agent reports
again or when the viewer rejoins the channel while the agent is online. The
bridge accepts only character names present in the current non-stale dashboard
roster and rejects arbitrary commands.

## Keep the dedicated client active

WoW 1.12.1 decides whether the viewer is AFK and when to idle-log it out from
local client input. Chat-channel traffic keeps the connection busy but does not
reset those timers. Leave the graphical viewer window in the foreground and
disable sleep and automatic screen locking on its host.

The Windows viewer setup can use the checked-in helper to send an otherwise
unused F15 key every 45 seconds. It checks the full path of the foreground
executable. The default is `Downloads\SoloCraft\SoloCraft 1.12.1\WoW.exe`
under the Windows user profile. Pass `-ClientPath` for a different installation.
Pass `-Check` to verify focus without sending input.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/keep-viewer-active.ps1
```

From WSL, translate the script path for Windows PowerShell:

```bash
powershell.exe -NoProfile -ExecutionPolicy Bypass \
  -File "$(wslpath -w scripts/keep-viewer-active.ps1)"
```

Run the helper at the same privilege level as `WoW.exe`; Windows will not let a
normal process send input to an elevated game window. On a Linux desktop, use
the equivalent native input-idle prevention for the focused WoW window.

## Live video on the LAN

The optional stream relay ingests OBS over loopback and serves one HLS stream through
the dashboard. Keep the dashboard and its administrative port bound to loopback.
Serve it to other devices through a gateway bound to the LAN interface with an explicit
source subnet allowlist. Proxy `/live/` through the same gateway as the dashboard so
both share an origin. The relay's playback port is internal to Docker. Leave router
port forwarding and public tunnels disabled for the dashboard and the relay.

Set `WOWSWARM_STREAM_PUBLISH_PASSWORD` in `.env` to a long random hex value and run:

```bash
scripts/server stream up -d --no-deps viewer-stream
scripts/server stream up -d --no-deps --build --wait dashboard
```

On the Windows viewer host, open OBS with a dedicated scene containing only the
SoloCraft WoW window. Select **Capture specific window**, disable desktop and microphone
audio, and use H.264 at 720p/30 fps and about 2 Mbps with a two-second keyframe interval.
Under **Settings → Stream**, select **Custom** and set the server to
`rtmp://127.0.0.1:1935/solocraft?user=obs&pass=<publish-password>`. Leave the stream
key empty. Start streaming once the spectator is in the world. Stop streaming before
entering credentials. Select a character in the dashboard and open **Live stream**
beside **Watch in WoW**. The stream carries the shared spectator camera and provides
browser playback controls only. Tap **Expand video** to fill the screen and
**Minimize video** to return to the dashboard while playback continues.

To include agent telemetry in the upload, duplicate the clean SoloCraft scene
and add an OBS **Browser Source** above the game capture. Set its URL to
`http://127.0.0.1:8091/stream-overlay` and its size to **1280 × 720**. Use the
same canvas size. Fit the game capture into a **900 × 554** bounding box at
**X 14, Y 76** using **Scale to inner bounds**. Leave the browser source at
**X 0, Y 0** so it can fill the header, side rail, and equipment strip.

The overlay follows the current camera target. It shows the reported agent loop,
decision and outcome, recent encounter outcomes, quests, equipment, and inventory.
Long lists page through their entries automatically. Switch back to the clean
SoloCraft scene to restore the full-size game for all viewers.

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
- **Viewer becomes AFK or logs out:** keep the graphical client in the foreground
  and run `scripts/keep-viewer-active.ps1`; confirm the host is not sleeping or
  locking the desktop.
- **Request stays Attaching…:** check `/wsv status` in the game client, confirm
  both characters are in the same faction, and confirm the bridge and addon use
  the same channel name.
- **Could not find `<agent>` after teleporting:** the addon retries `.goname` for
  30 seconds and the bridge retries a transient timeout with a new request. If
  the message persists, check that the agent is still online, has finished its
  loading screen, and that the bridge and viewer characters are in the same
  faction.
- **Camera stops following:** the addon revalidates the target every five
  seconds and reacquires it when it disappears. Check `/wsv status` and the
  bridge log if the camera does not return to the selected agent.
- **Bridge log says GM level 2 is required:** run
  `scripts/server gm account set gmlevel VIEWERBRIDGE 2` and restart the overlay.

Local checks:

```bash
uv run pytest tests/unit/test_viewer_bridge.py tests/unit/test_dashboard.py -n 0
uv run pytest tests/unit/test_viewer_deployment.py -n 0
```

### Direct graphical player overlay

The same 1280 × 720 OBS browser source at `/stream-overlay` can follow a directly controlled 800 × 600 client. While the graphical test is broadcasting, the overlay shows the last completed decision, the interaction outcomes and current intent reported by the vision model, inference time and the last six inputs. The next frame can be under analysis while the previous decision remains visible. “Key sent” confirms that the window accepted the input messages. Gameplay success needs separate evidence. The spectator overlay resumes at logout or after 15 seconds of silence.

Run `tests/server/test_vision_buttons.py` with the live server fixtures, `--long-scenarios -n0`, and `WOWSWARM_PHASE2_AUDIT=1`. Use a dedicated private client directory in `WOWSWARM_BUTTON_CLIENT`, with stock bindings, no saved login, windowed 800 × 600 and both realm settings pointing to the same local test server. Supply an unused private directory in `WOWSWARM_BUTTON_OUTPUT`. Keep the spectator and its reconnect monitor offline for direct broadcasts. Set `WOWSWARM_BUTTON_BROADCAST=1` only when the dedicated OBS capture is ready. For a live demonstration, create an empty file called `hold` inside the output directory before launch. Remove it when the HLS relay is ready. The hold expires with an error after two minutes. Restore the spectator after the test with the relay paused during sign-in.

The disposable account starts with stock bindings. At setup the fixture checks the supported keyboard and mouse bindings against `WTF\DefaultBindings.wtf` in the local client archives. The same control table supplies the model’s key reference, keyboard dispatch and overlay labels. Slot numbers describe keybinds only. Ability names depend on the visible action bar. Custom bindings and modifier chords are unsupported.

The controller samples only the new game window. It never uses the in-game screenshot command. `WOWSWARM_BUTTON_FRAMES` accepts 1, 2 or 3. With two frames the model sees the previous view, the intervening key and the current view. No desktop, OBS decorations, gameplay API, or server reads enter the model input. The dashboard receives only display fields through `/api/vision-player`. Frames and decisions remain in the private output directory. Create a file named `stop` there for early teardown.

The graphical player and `scripts/encounter-swarm.py` use the same level-20 objective from `wowswarm.evaluation.adventuring`. The graphical trial ends at its decision budget or when stopped. It does not inherit the swarm’s skills, memory or learning loop. The vision model gets a short controls and icon reference, two notes it rewrites each turn (confirmed interaction outcomes and current intent), its last six inputs, and a rolling window of frames. Mouse coordinates use a 0–1000 scale on each axis. The overlay reports the corresponding client pixels. The controller raises the dedicated window, moves the Windows pointer briefly for picking, and posts button input only to that game window. A hover persists until the next frame. Moving the pointer elsewhere cancels a pending click. Use this mode on an idle desktop.

The graphical fixture enables Instant Quest Text for each new disposable account through its own `SavedVariables.lua`. For the quest trial, enable the stock click-to-move setting in the dedicated copy by setting `SET AutoInteract "1"` in `WTF/Config.wtf`. Set `WOWSWARM_BUTTON_MODEL=qwen3.8:27b`, `WOWSWARM_BUTTON_FRAMES=2`, and `WOWSWARM_BUTTON_REQUIRE_QUEST=1`. The last option affects scoring only. The fixture verifies an empty starting quest log and records server XP, position and quest rows in `outcome.json` after logout and before deleting the temporary account. Any active or rewarded quest qualifies. No NPC, quest name, route, or target position is supplied to the model.

### Screen-only trial observations

Two short trials used Qwen3.8 27B, two successive screenshots, click-to-move and the level-20 goal. The model wrote its own interaction outcomes and next intent each turn. These notes can contain visual mistakes.

* At the normal human spawn, Silokago accepted A Threat Within on move 5. The server recorded quest 783, unrewarded, after 20 moves. The model confused the target’s level with its own.
* With the expanded key reference, Nenefefe started with the weapons shop already open and blank notes. The model closed it, reopened it once, then recorded that the shop offered no quest and walked away. It overlooked a quest marker and tried to interact with an apparent NPC while facing a pillar. The controller was reattached after move 13 with its notes, inputs and previous frame preserved. After 25 moves the server recorded no quest.

These are different starting conditions. Neither run isolates the effect of changing the prompt.
