# Headless client

`wowswarm.client` is a game client without graphics, in Python. It speaks the
1.12.1 protocol to the login and world servers, the same way the real client
does. Each agent will control one of these (REQUIREMENTS.md R3).

```python
from wowswarm.client.client import HeadlessClient
from wowswarm.config import ServerSettings

client = HeadlessClient(
    ServerSettings.from_env(), "ACCOUNT", "password", journal_path="journals/Name.jsonl"
)
await client.connect()
await client.enter_world("Name", race="human", class_="warrior")  # creates it if needed
client.nearby(30)  # creatures, players, objects within 30 yards
await client.say("Hello")
await client.move_to(x, y, z)  # follows a walkable route on the ground
await client.logout()
```

## What it knows (R4)

Only what the server sends to this client:

- **Objects** (`client.objects`): every creature, player and game object the
  server reports, with position, level, health and the like. Names come from
  the same lookups a real client makes: creature, game object and player name
  queries. Moving creatures are tracked from their announced paths.
  - The server sends other units' health as a percentage, as it does to real
    clients.
  - Transports such as ships and zeppelins are reported even from other
    continents; `nearby()` filters by distance.
- **Chat** it hears, with the sender's name.
- **Its own position**, which it maintains itself, as a real client does. The
  server accepts what clients report, checks it (see "Movement checks") and
  corrects it with teleports.

## The journal (R25)

Every observation and action goes into the journal: in memory, and with
`journal_path` also as a JSON Lines file that survives restarts. Each event has
a time `t`, a `kind`, and data. Current kinds:

| Kind | Meaning |
|---|---|
| `connected`, `character_created`, `entered_world`, `logged_out`, `disconnected` | Session events |
| `appeared`, `disappeared` | An object came into or left the client's view |
| `identified` | A name arrived for an object already seen |
| `chat` | Chat the client heard (not its own) |
| `said`, `move_started`, `move_finished`, `move_interrupted`, `move_failed` | The client's own actions |
| `cinematic_skipped` | A new character's intro cinematic was skipped |
| `teleported` | The server moved the character |
| `unparsed`, `client_error` | A message that failed to parse or handle (should not happen) |

`journal.query(kinds, since, until)` filters events; summaries for the model
come later (M3).

## Logging in like a real client

- **Integrity proof.** The login server runs with `StrictVersionCheck`, so the
  client proves it is a genuine 1.12.1 client. It does this the way the real one
  does: an HMAC over `WoW.exe` and four DLLs, keyed by the server's challenge.
  The files are read from `WOWSWARM_CLIENT_DIR`. Nothing derived from them is
  stored in this repository.
- **Order of messages.** The server expects a real client's order: list the
  characters before creating one, and send `CMSG_SET_ACTIVE_MOVER` after
  entering the world. Without it, the server ignores movement.

## Moving (M2)

The server trusts the positions clients report, so the client has to find
walkable routes and the ground itself. A real client does this from its own
game data; ours asks the navigation service (`services/navigation`, started by
`scripts/server up`), which loads the data the server's extractors made from the
game client, once for all clients:

- **Routes** come from the navigation meshes (`mmaps`), with the same Detour
  library the server uses to move creatures.
- **Heights** come from the terrain heightmaps (`maps`) and the collision models
  of buildings, bridges and caves (`vmaps`), read with VMaNGOS's own code and
  chosen with the server's own logic (`TerrainInfo::GetHeightStatic`). Every
  route point is put on the ground this way, as the server does for creatures:
  the meshes alone sit up to 0.7 yards above the ground. This makes the service
  GPLv2, like VMaNGOS (`services/navigation/LICENSE`); the rest of the repository
  only talks to it over HTTP.

`move_to` then runs along the route the way a real client reports running:
`MSG_MOVE_START_FORWARD`, a heartbeat every 0.5 s, `MSG_MOVE_SET_FACING` at the
exact moment of each turn, and `MSG_MOVE_STOP`. Other clients draw a running
character by moving it along its facing at run speed until the next update, so
these must agree with that, or the character jumps on their screens. Speed is
measured along the ground; climbing does not slow a runner.

A new character's first login plays the intro cinematic, during which the
server shows the player the cinematic's view and nearby players do not see its
updates. The client skips it as a player would, with a short delay, before
`enter_world` returns.

### Movement checks

The server runs its movement checks (anticheat) in log-only mode: anything a
real client could not do (too fast, teleporting, climbing walls, flying and so
on) is written to `Anticheat.log` and changes nothing in the game. Every server
test fails if its characters cause such a line. A check needs a few detections
before it logs, so a single bad step can go unnoticed; continuous errors cannot.

### Knowing the server applied a move

The server handles movement in a separate queue from everything else and
answers none of it, so there is no way to wait for "the server has handled my
movement". `client.sync()` waits for chat, queries and other world messages
only. To check a move, check its effect: another client seeing it, or the
saved position after `saveall` (tests poll for it). For the same reason,
`logout()` and `close()` wait until a second has passed since the last movement
message, or the server could save the character a few steps short.

## Libraries

- [`wow_srp`](https://pypi.org/project/wow-srp/) (Rust): SRP6 login and the
  header cipher.
- [`wow_world_messages`](https://pypi.org/project/wow-world-messages/): parses
  server messages. Its client-side writers have bugs (wrong header cipher,
  strings sized by characters), so client messages are built in
  `client/packets.py`, and the framing is ours too. A message that fails to
  parse is logged and skipped, without breaking the connection.

## Tests

`tests/unit/client/` covers message layouts, parsing, objects and the journal.
`tests/server/test_m1_client.py` and `test_m2_navigation.py` run real clients
against the server and check the results in the server's databases, or with a
second client as an observer (R21):

- login, and a wrong password being refused
- the character being online while connected
- the creatures the client sees matching the world database's spawns
- movement being saved by the server and seen by another client
- `/say` being heard by a nearby client
- the journal file recording the session
- routes up the Northshire Abbey tower, following the floor, saved by the server
- heights matching creature spawn points on both continents
- a watching client receiving every movement update and never seeing a jump
- new characters being visible to players nearby

The `world` fixture in `tests/conftest.py` gives each scenario fresh accounts
and characters, and removes them afterwards.
