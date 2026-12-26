# Graphical and headless client parity

The opt-in live probe compares build 5875 on a Windows desktop with our normal
headless client against the same isolated VMaNGOS realm. It records game messages
at the server for one disposable non-GM character after login. A second disposable
account operates the server's per-character log. The fixture reads and removes
its own temporary logs. Only aggregate counts, NPC entries, movement samples and
status results go into reports.

## Reproduction

Use an isolated realm on 127.0.0.2 with the usual server-test environment,
the navigation service, Docker and an unlocked Windows desktop accessible
from WSL. The container must run VMaNGOS as vmangos with a writable
/home/vmangos. Use a separate private build 5875 client directory with
realmlist.wtf set to `set realmlist 127.0.0.2`, stock 800×600 windowed
login, no remembered account, no third-party addons and default W/A/D keys.
Close this copy before running. Keep its WDB between warm trials. Start with
an empty WDB in the private copy for a cold trial.

```sh
export WOWSWARM_PARITY_CLIENT=/path/to/disposable/windows/copy
export WOWSWARM_PARITY_CONTAINER=wowswarm-phase2-isolated-mangosd-1
export WOWSWARM_PARITY_REPORT="$(mktemp -d)"
.venv/bin/python -m pytest -n0 --long-scenarios -s tests/server/test_client_parity.py
```

Run sequentially because the graphical copy is shared. The helper addresses
only the window it launched. Normal test account teardown handles both
characters. The test checks that the route and control conditions matched.
Read movement.json and sarvis.json for the differences between clients.

## Northshire

The graphical client runs three straight segments separated by two stationary
keyboard turns. The headless client uses move_to with navigation enabled for
each recorded stop, with turn between segments. There is no replay of movement
packets. Endpoints are supplied, so this tests execution and perception along a
matched route. It says little about autonomous route selection, climbing, falling
or avoidance.

Server interval measurements use the PKT receive clock from each forward start
to its first heartbeat and then between heartbeats. Forward duration uses each
client's movement clock, excluding turns and pauses. Distance sums horizontal
displacements on these straight legs. The observer stages both clients outside
the area, starts logging, then summons the character to the start. Requests
during staging at the start count separately from requests after the first
forward movement. Discovery XP can only be awarded once on the shared character.
Roaming creatures and cache state can also change message counts.

## Deathknell

For Rude Awakening, first place the player behind the chapel wall at the closest
miss in the exploration trace, then beside Sarvis, then behind the wall again.
Use quest status 1 (ready). Compare the time of the first status query and
the corresponding server response. A quest status response alone does not
establish what the player saw on the minimap.

In a separate stock UI check at the first position, Sarvis was 19.48 yards away
with terrain line of sight blocked. The yellow minimap dot disappeared when
the player abandoned the quest without moving. With status 3 (incomplete) it
was absent throughout. The exploration fixture in test_exploration.py set
status 3 for every quest. Treat the old Sarvis benchmark as a visual sighting
test only. A future turn-in discovery benchmark needs live-equivalent quest
readiness and separate metrics for minimap contact, visual sighting and reward.

Before the change, the graphical client queried 13 quest givers including
Sarvis. His server reply was REWARD2. The headless client queried one, then
queried Sarvis only at the second position and got the same reply. The old
appearance and disappearance handlers tied status to line of sight.

## Northshire measurements before the change

Three matched pairs were run on December 25, 2026. The first started logging
after area entry and verified the control route. The next two included area
entry. The table shows the pair that began with an empty graphical WDB.

| Metric | Graphical | Headless |
| --- | ---: | ---: |
| Distance in yards | 67.704 | 67.704 |
| Time moving forward in ms | 9672 | 9676 |
| Median server heartbeat interval in ms | 500 | 501 |
| Starts / heartbeats / stops | 3 / 18 / 3 | 3 / 18 / 3 |
| Distinct quest givers queried before moving | 8 | 3 |
| Additional distinct quest givers queried after moving | 2 | 1 |
| Repeat status queries | 0 | 2 |
| Creature template requests | 18 | 15 |
| Game object template requests | 19 | 0 |

The server logged stop positions within 0.001 yard across all three pairs.
Keyboard turning used start-turn and stop-turn. The headless client sent one
set-facing per turn. One warm run had 17 headless heartbeats because the stop
fell at the five-second boundary. Both clients received AVAILABLE for Deputy
Willem. All other returned statuses were NONE, including those that only the
graphical client requested. The two repeat requests match journal disappearance
and reappearance of Drusilla La Salle and Dane Winslow.

The warm graphical client sent zero creature and game object template requests.
The same questgiver difference persisted. The cold client cache included
18 wooden bench templates and a book as well as transport records. Template
requests do not prove a player can see or interact with a given object.
The graphical client also reported a landing after the summon. Its first
movement started about 0.36 yard lower than the headless client. This is
a placement difference to isolate in a future slope and falling test.

## Results after separating knowledge, perception and actions

The same Northshire course with an empty graphical cache yielded the following results.

| Metric | Graphical | Headless |
| --- | ---: | ---: |
| Distance in yards | 67.599 | 67.599 |
| Time moving forward in ms | 9657 | 9663 |
| Median server heartbeat interval in ms | 501 | 501 |
| Starts / heartbeats / stops | 3 / 18 / 3 | 3 / 18 / 3 |
| Distinct quest givers queried before moving | 8 | 8 |
| Additional distinct quest givers queried after moving | 2 | 2 |
| Repeat status queries | 0 | 0 |
| Creature template requests | 18 | 18 |
| Game object template requests | 20 | 20 |

The quest giver entries and replies matched across the two clients.
The graphical client still sent keyboard turn, landing, time skipped, tutorial
and zone messages that differ from our headless movement and setup.

In Deathknell both clients made 13 status queries while behind the wall, then
zero beside Sarvis and zero on returning behind the wall. Both received
REWARD2 at the first position. One additional headless creature template
query at the first position remains unexplained. The graphical client also
sent landing and zone updates. The test verifies quest status parity and
the limits on player observations separately.

- **Client knowledge.** Metadata queries happen when eligible objects enter
  the stream. Status lives on the individual spawn. Losing visual contact
  leaves that status intact. Removal, a new spawn, changes to NPC roles and
  quest log changes discard or refresh it.
- **Player perception.** Hovering over the yellow dot in the stock client
  displayed Shadow Priest Sarvis behind the wall. A second check observed
  a dot about 81 horizontal yards away which disappeared on abandonment.
  The planner and inspect_state receive minimap_turn_ins with the tooltip
  name when available, an eight-way bearing and distance rounded to five
  yards. The existing 100-yard tracking cap is an approximation. Exact
  minimap zoom and indoor range limits have not been measured.
- **Actions.** A dot cannot resolve a target or grant interaction access.
  The chapel test checks nearby, the visible reward list, direct targeting,
  conversation and explicit status checks. The scripted Northshire delivery
  test uses public bearings to scout until Marshal McBride is visible and
  checks the quest reward and XP in the server database.

## Other minimap channels to compare

Resource tracking already has a separate path in client/professions.py for
herbs and minerals. Test its tooltip detail, range and occlusion separately.
Candidate gaps include treasure and special resource tracking, creature
tracking, Hunter's Mark, group positions and pings. Corpse positions and
guard directions already have dedicated sources. The Sarvis test establishes
only the ready turn-in case. It does not establish the display rules of
other minimap channels or imply that every status query draws a dot.
