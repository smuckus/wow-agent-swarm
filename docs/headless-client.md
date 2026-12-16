# Headless client (M1)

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
await client.move_to(x, y, z)  # straight line; pathfinding comes in M2
await client.sync()  # wait until the server has handled all of the above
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
  server accepts it (anticheat is off) and corrects it with teleports.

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
| `said`, `move_started`, `move_finished`, `move_interrupted` | The client's own actions |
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
`tests/server/test_m1_client.py` runs real clients against the server and checks
the results in the server's databases, or with a second client as an observer
(R21):

- login, and a wrong password being refused
- the character being online while connected
- the creatures the client sees matching the world database's spawns
- movement being saved by the server and seen by another client
- `/say` being heard by a nearby client
- the journal file recording the session

The `world` fixture in `tests/conftest.py` gives each scenario fresh accounts
and characters, and removes them afterwards.
