# Running the server locally (M0)

The server is [VMaNGOS](https://github.com/vmangos/core) for client 1.12.1
(build 5875), run with the prebuilt images from
[vmangos-deploy](https://github.com/mserajnik/vmangos-deploy). Everything goes
through `scripts/server`, which reads `.env` in the repository root.

Game data never goes into this repository (REQUIREMENTS.md R24). The extracted
data, logs and the copied client files live under `WOWSWARM_DATA_DIR`, which
must be outside the repository; `scripts/server` refuses a path inside it.

## Prerequisites

- WSL2 (Ubuntu) with Docker Engine and the Compose plugin, or any Linux host
  with Docker.
- [uv](https://docs.astral.sh/uv/) for the Python tooling and tests.
- A WoW 1.12.1 (build 5875) client of your own.
- About 15 GB free disk space for the copied client data and extracted data.

On WSL, Docker Engine needs systemd. Make sure `/etc/wsl.conf` contains:

```ini
[boot]
systemd=true
```

Then run `wsl --shutdown` from Windows and reopen the WSL terminal. `docker
version` should then show both a client and a server. Without systemd,
`sudo service docker start` starts it for the current WSL session only.

With `networkingMode=mirrored` in `.wslconfig`, the Windows game client reaches
the server at `127.0.0.1`.

## First-time setup

1. Create your settings:

   ```bash
   cp .env.example .env
   ```

   Set `WOWSWARM_DATA_DIR` to an absolute path outside the repository,
   `WOWSWARM_CLIENT_DIR` to your client folder, and change all passwords.

2. Extract the client data. This copies the client's `Data/*.MPQ` files into
   `WOWSWARM_DATA_DIR` (the client folder itself is only read) and runs the
   VMaNGOS extractors. Building the movement maps takes hours.

   ```bash
   scripts/server extract
   ```

   Extraction also indexes visible portal artwork in `portal-art.json`. For an
   existing extraction, run `scripts/server portals` once and rebuild the
   navigation image with `docker build -t wowswarm-navigation:local services/navigation`
   before starting the stack. Clients use its batched `/sight` endpoint. If the
   service is unavailable they withhold nearby objects and log `sight_unavailable`.

3. Start the server. The first start also creates and fills the databases,
   which takes a while.

   ```bash
   scripts/server up
   ```

4. Create the admin account that tooling and tests use for GM commands over
   SOAP. This types into the server console once; after that, SOAP does
   everything.

   ```bash
   scripts/server bootstrap
   ```

## Logging in as a GM with the real client

Create an account for yourself and make it a Game Master (level 3):

```bash
scripts/server gm account create <name> <password>
```

```bash
scripts/server gm account set gmlevel <name> 3
```

In your client folder, set `realmlist.wtf` to:

```text
set realmlist 127.0.0.1
```

Then start `WoW.exe` and log in. GM characters are invulnerable by default
(`GM.CheatGod` in `server/config/mangosd.conf`).

## Day to day

| Task | Command |
|---|---|
| Start / stop | `scripts/server up` / `scripts/server down` |
| Prebake road segments from the copied terrain MPQs | `scripts/server roads` |
| Follow the world server log | `scripts/server logs mangosd` |
| Run a GM command | `scripts/server gm server info` |
| Show image references | `scripts/server images` |
| Refresh the checked-in image lock | `scripts/server update-images` |
| Run all tests (8 at a time; `-n 0` for one at a time) | `uv run pytest` |
| Require the server tests to run (fail instead of skip) | `WOWSWARM_REQUIRE_SERVER=1 uv run pytest` |
| Rebuild the navigation service after changing it | `scripts/server compose up -d --build navigation` |
| Apply a `mangosd.conf` change without a restart (most settings) | `scripts/server gm reload config` |

## Tests

Tests marked `server` check real game state through the GM console (SOAP) and
the server databases, never screenshots or model judgment (R21). The fixtures
in `tests/conftest.py` give each test:

- `gm`: run a GM command and get its output, e.g. `gm("server info")`.
- `query`: run SQL against `realmd`, `characters`, `mangos` or `logs`.
- `saveall`: flush online characters to the database before asserting.
- `temp_account`: create throwaway accounts that are deleted afterwards. The test
  fails if the server's movement checks flagged any of them (read from
  `Anticheat.log` under `WOWSWARM_DATA_DIR`). The Botting heuristics are ignored
  for these scripted clients; physical movement checks still apply.
- `eventually`: poll a query until it holds; `before=` runs ahead of each try,
  for example a `saveall`.
- `world`: run an async scenario with headless clients (docs/headless-client.md).

They skip when no server is reachable, so CI (which has no game data yet) runs
only the lint and unit tests.

### Long gameplay scenarios

Pass `--long-scenarios` to run multi-stage live scenarios. They are skipped
during ordinary pytest runs. For example, this runs *The Stolen Journal*
against a configured realm.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_stolen_journal.py
```

The scenario starts a level-5 dwarf paladin outside the cave with its
prerequisite quests complete and the journal quest active. She fights in and
out, loots Grik'nir's journal, and claims the reward from Grelin Whitebeard.

The readable-landmark scenario starts a disposable human in Goldshire and walks
to Sentinel Hill across Elwynn Forest and Westfall. It reads the two multi-page
history plaques, verifies the server-returned page chains, samples the
character's position, zone and health every 0.5 seconds during travel, and
checks the final saved position without changing money or inventory.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_readable_objects.py
```

The game-manual scenario resolves the documented consumable-stack and
Hearthstone rules through the static manual, then verifies the 10-second cast,
teleport home, saved home bind and approximately 60-minute server cooldown on
a disposable character:

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_game_manual.py
```

The professions scenarios train Herbalism and Alchemy at their Goldshire
trainers, buy one five-vial bundle, gather active pooled Silverleaf and
Peacebloom spawns in Elwynn Forest, and crafts a Minor Healing Potion. The
Herbalism runner activates Find Herbs and carries rank-six Thorns supplied by a
disposable Druid. It inspects health, combat flags, inventory, money, tracked
resources and skill values throughout the run, recovers from interruptions by
clearing combat and facing and retrying the same node, and verifies the saved
server database rows. The disposable character is funded with exactly 40
copper: 10 copper for each Apprentice training fee and 20 copper for the vial
bundle. Every copper is consumed by those normal game sinks.

`test_m2_all_professions.py` covers the other nine primary/secondary paths:
Skinning, Leatherworking, Tailoring, Enchanting, Mining (including Find
Minerals, repeated taps on one vein and smelting), Blacksmithing, Engineering,
First Aid, Cooking at a campfire, and Fishing with an equipped pole and real
bobber catch. Each
scenario continuously samples character/game state and verifies persisted
skills and inventory. All temporary items stay on disposable characters and
are consumed by normal profession sinks or removed at teardown under R28.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_professions.py
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_all_professions.py
```

The portal scenario verifies the Stormwind Stockades entrance and exit area
triggers. An under-level disposable character is denied with the server's
level-15 message; a qualified character walks from a Stormwind street to the
entrance, enters map 34, walks to the exit trigger, and returns to map 0. The
test checks the character's position, map, trigger observations and saved
database rows at each transition and changes no money or items.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_portals.py
```

The scheduled-transport scenario starts at Menethil's Innkeeper Helbrek, walks
to the dock and onto the ship's open deck, waits for Serenity's Shore, rides to
Auberdine, walks to Innkeeper Shaussiy, and binds home at the destination. It
verifies the computed schedule against the server's transport period, checks
character health, map, world position and saved server positions throughout the
walk and ride, validates the local-offset map transition, and confirms both the
final character row and the destination home bind. No money or items are changed
and the disposable character is removed at teardown under R28.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_transports.py
```

The Deeprun Tram scenario starts at Ironforge's Innkeeper Firebrew, walks to
the tram entrance, enters map `369`, waits for Subway entry `176081` at the
south station, boards and rides through the tunnel to Stormwind, then exits to
map `0`, reaches Innkeeper Allison and binds home there. It reconstructs the
car motion from `TransportAnimation.dbc`, continuously compares client and
saved server positions across the 143.333-second cycle, validates the tunnel
depth and full north-south travel, and leaves both the final character row and
the destination home bind on the disposable test character. No money or items
are changed and the temporary account is removed at teardown under R28.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_deeprun_tram.py
```

The discovered-travel scenario starts at Stormwind's Innkeeper Allison, binds
home, records signpost and guard-dialogue clues, observes Dungar Longdrink's
flight map, flies to Sentinel Hill, returns with the Hearthstone, and reloads
the persisted graph in a new client instance. The disposable character is
funded with exactly the 110-copper flight fare, which the normal flight sink
consumes. The scenario continuously samples character health, map, position
and money from the client and database and verifies that every learned
connection retains its source, evidence, confidence and recency.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_travel_graph.py
```

The combat-recovery scenario starts an injured disposable level-1 warrior near
the Northshire Kobold camp and verifies a single pull, potion use while in
combat, a deliberate two-enemy pull, retreat until the server clears combat,
and out-of-combat recovery with a class-12 quest item. It samples character
health, position and combat state continuously, checks periodic and final
saved database rows, and verifies both temporary items are consumed by their
normal use spells with no money involved (R28):

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_combat_recovery.py
```
The road baseline also uses `--long-scenarios` because its five characters follow
five distinct adjacent-zone routes of up to roughly 5,200 yards, each starting
and ending at a different innkeeper. See `docs/headless-client.md` for its
command, assertions and the road baker.

### Prebaked roads

`scripts/server roads` reads the copied `patch.MPQ` and `terrain.MPQ` client
archives, the extracted liquid maps and the area tables, then writes compact
road graphs to `WOWSWARM_DATA_DIR/mangosd/extracted-data/roads/`. Runtime clients
only load those files; they never decode MPQs or run image processing during
play. Pass a zone name or `map-area` with `--only` to rebake one zone, for
example `scripts/server roads --only "Elwynn Forest"`.

The road files contain geometry and a tile index only. They have no town names,
destinations or transport connections (REQUIREMENTS.md R4, R6b, R27), and they
remain outside the repository with the other private client data (R24).

### Keep tests economically neutral (R28)

Setup money and items belong only to disposable test characters and must be
consumed by normal game sinks or removed with those characters during teardown.
For example, the mail test funds exactly 30 copper on its sender, verifies the
postage consumes it, and leaves its recipient unfunded. Never transfer artificial
value to persistent characters, change their balances, or change global drop
rates or prices for test convenience. Use the `temp_account`/`world` fixtures so
cleanup runs even when a scenario fails.

`new_client(before_login=prepare)` optionally runs test setup after character
creation and before login. The callback must wait for the new character's row
to be saved before updating it; character creation writes asynchronously.

## Configuration changes from vmangos-deploy's defaults

`server/config/mangosd.conf` and `server/config/realmd.conf` are copies of
vmangos-deploy's examples. The header of each lists what differs: a PvE realm
(`GameType = 0`), SOAP enabled, and the movement checks on in log-only mode.

Edit these files in place (an editor, or a script that rewrites the same file).
Tools that replace the file instead, such as `sed -i`, leave the running
container reading the old one until it restarts. Game ports bind to
`WOWSWARM_BIND_ADDRESS`; MariaDB, SOAP, navigation and dashboard bind separately
to `WOWSWARM_ADMIN_BIND_ADDRESS`. Both default to `127.0.0.1`.

`scripts/server` loads `server/images.env` before `.env`; those variables pin
both VMaNGOS images to immutable SHA-256 digests. Starting or rebuilding the
stack therefore cannot silently select a newer upstream image. The navigation,
dashboard and runtime Dockerfiles pin their base images the same way. OS
environment variables and values in `.env` take precedence when you need a
private mirror.

```bash
scripts/server images
# ghcr.io/mserajnik/vmangos-database@sha256:...
# ghcr.io/mserajnik/vmangos-server@sha256:...
```

Refreshing the lock is an explicit operation. It pulls the current upstream
tags, records their repository digests, and leaves the file as a reviewable Git
diff:

```bash
scripts/server update-images
git diff -- server/images.env
```

The upstream registry expires old images. For a long-lived deployment, copy the
two pinned images into a registry you control and set their immutable references
in `.env`:

```dotenv
WOWSWARM_SERVER_IMAGE=registry.example/wow/vmangos-server@sha256:...
WOWSWARM_DATABASE_IMAGE=registry.example/wow/vmangos-database@sha256:...
```

Run `scripts/server images` after changing either value to confirm Compose will
use the intended digests.

### Phase 1 acceptance scenarios

The unknown-road scenario starts with a road and a heading, chooses branches
from local junction observations, and stops at the first visible settlement.
The Sarkoth baseline plays both quest steps, from Hana'zua's offer through
the scorpion fight to the report at the Den. Both verify saved server state.

The live event tests use callbacks for nearby-player discovery, speech and
invitation. The combat scenario uses the reaction scheduler to stop and
resume travel during a pending planner call. The travel discovery tests
observe learned connections. Portal and
tram scenarios consume live transition and arrival observations. The aura
scenario maintains Frost Armor and uses Escape Artist in response to a
Defias Trapper's Net. The exchange tests exercise visible equipment, trade,
and cash-on-delivery settlement and return. They use only disposable accounts.
The mail test advances the delivery timestamp on its own disposable letters
so the scenario can run with the realm's ordinary delivery setting.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest -n 0 tests/server/test_m2_{live_events,auras,trade,mail,hearthstone,quests}.py
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_{combat_recovery,road_travel,portals,deeprun_tram}.py
```

### Phase 2 single-agent baseline

The Sarkoth single-agent baseline runs one real OpenAI-compatible planner over
player-visible observations and a bounded set of player-equivalent skills. The
test launches the agent in a fresh worker process, terminates that process
immediately after Sarkoth quest 790 is accepted, and resumes the same character
from the durable plan and skill library in a second process. The replacement
must reconcile the unknown outcome from its new client journal before planning
again. The test then verifies in the server database that quests 790 and 804
were both rewarded; the agent cannot pass by calling `finish`.

Start the local 14B backend, then run the opt-in trial with the matching Qwen
tokenizer:

```sh
scripts/inference start
WOWSWARM_REQUIRE_SERVER=1 \
WOWSWARM_INFERENCE_URL=http://127.0.0.1:11434/v1 \
WOWSWARM_MODEL=qwen2.5:14b \
WOWSWARM_BENCHMARK_TOKENIZER=/path/to/tokenizer.json \
WOWSWARM_BENCHMARK_REPORT=/tmp/wowswarm-sarkoth-baseline.json \
uv run --locked pytest --long-scenarios -n 0 -s tests/server/test_m3_quest_baseline.py
```

The report records elapsed wall time across both worker processes, deaths,
planner calls and endpoint time, token use, invalid actions, confirmed rewards,
the restart reconciliation evidence, and the server-verified quest rows. Set
`WOWSWARM_SARKOTH_TIME_BUDGET_SECONDS` or
`WOWSWARM_SARKOTH_DEATH_BUDGET` to enforce provisional gate budgets; when
unset, the test records the measurements without inventing a threshold.
