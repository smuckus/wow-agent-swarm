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

The object stream is private protocol state. `PlayerPerception` publishes
observations to the client object index. Nearby searches, action resolution,
mob tags, telemetry and memory consume this filtered view. The client keeps
inactive objects privately because the server can activate one with a field
update alone.

- **Sight** checks terrain and static collision from the character to nearby
  objects in a batch about every 250 ms. If the character moves at least
  3 yards or changes maps during a check, the client discards the old result
  and retries once immediately. The planner waits for a current view after
  movement. Sight is omnidirectional and limited to 130 yards. This approximates player visibility without a camera or dynamic
  door collision. Missing geometry or a failed request hides the affected
  objects. Losing sight invalidates current action handles. Previously observed
  locations can remain in memory.
- **Creatures** have a separate combat eligibility check. A visible immune
  NPC can still be useful for dialogue. Health comes from the server as a
  percentage. Very high enemy levels appear as a skull. Enemy buffs require
  the server's aura visibility flag. Harmful effects remain visible.
- **Containers and resources** require the character's activation flags.
  A visible container may still be locked, in use, or hold restricted loot.
  Untracked herbs and minerals have a 30-yard detail limit. Matching tracking
  extends detection to 100 yards. An occluded minimap pin has no usable GUID
  or elevation. Approach it and acquire sight before gathering.
- **Transports** use the local animation phase to determine their current
  map and position before they can generate sightings.
- **Chat** it hears, with the sender's name.
- **Its own position**, which it maintains itself, as a real client does. The
  server accepts what clients report, checks it (see "Movement checks") and
  corrects it with teleports.

The separate static mechanics reference is queried through
`wowswarm.reference.load_manual()`; see [game-manual.md](game-manual.md). Live
client observations take precedence when the manual and server disagree.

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
| `targeted`, `faced`, `turned`, `action_sent`, `action_failed` | Combat/loot controls, facing updates and failures, including server reasons |
| `spellbook`, `spell_learned`, `spell_removed` | Spells the server says the character knows |
| `trainer_offers`, `spell_trained` | Trainer offers and confirmed training purchases |
| `professions`, `tracking_activated`, `crafted`, `gather_opened`, `skinning_opened`, `disenchant_opened`, `fishing_opened`, `gameobject_custom_anim`, `fish_escaped`, `fish_not_hooked` | Profession skill changes, minimap tracking, crafting, gathering, skinning, disenchanting and fishing |
| `unit_changed`, `attack_started`, `attack_stopped`, `melee` | Health/resources/flags and melee combat observed nearby |
| `cast_started`, `spell_launched`, `spell_damage` | Casting, hits/misses and spell damage observed nearby |
| `loot_opened`, `loot_removed`, `loot_closed`, `money_looted`, `item_received` | Loot windows, removed slots and received items/money |
| `item_changed`, `item_use_result`, `item_equipped`, `item_unequipped` | Inventory stack/charge/durability changes, accepted item use and equipment moves |
| `bindpoint`, `player_bound`, `home_bound` | Home bind location, confirming innkeeper and completed bind action |
| `talent_learned`, `talent_reset` | A learned talent rank or completed class-trainer respec |
| `auction_opened`, `auction_list`, `auction_owner_list`, `auction_bidder_list` | Auctioneer session and browse/owner/bid listings |
| `auction_listed`, `auction_bid_placed`, `auction_bought_out`, `auction_cancelled` | Auction writes and local transaction outcomes |
| `auction_owner_notification`, `auction_bidder_notification`, `auction_removed_notification`, `auction_result` | Auction events and command results received from the server |
| `flight_map`, `new_taxi_path`, `taxi_node_status`, `flight_started`, `flight_arrived` | Flight master maps, node discovery and taxi travel outcomes |
| `road_started`, `road_finished`, `road_failed` | Local or destination-directed road travel outcomes |
| `vendor_stock`, `item_bought`, `item_sold`, `item_bought_back` | Observed vendor offers and transaction results |
| `dialog`, `dialog_closed`, `npc_text`, `gossip_poi`, `questgiver_status`, `quest_info` | NPC dialogue, gossip options, exact map pins and quest text received |
| `readable_opened`, `page_text` | A readable object opened and the page chain returned by the server |
| `area_trigger_used`, `area_trigger_message`, `area_trigger_denied`, `portal_traversed` | Area-trigger requests, server requirement messages, denials and observed map transitions |
| `transport_observed`, `transport_boarded`, `transport_stopped`, `transport_departed`, `transport_map_changed`, `transport_left` | Moving transport discovery, boarding, dock stops, map changes and leaving |
| `transfer_pending` | A server-initiated map transfer, including transport identity when the character is aboard |
| `travel_connection_learned`, `travel_connection_updated`, `travel_connection_verified` | A structured discovered travel connection was created, enriched by new evidence, or confirmed by an observed outcome |
| `quest_log`, `quest_accepted`, `quest_abandoned` | This character's quest log and confirmed changes |
| `quest_kill`, `quest_item`, `quest_complete`, `quest_failed`, `quest_rewarded`, `xp_gained` | Objective credit, completion, failures and rewards |
| `mail_arrived`, `mail_list`, `mail_sender_identified`, `mail_text`, `mail_read`, `mail_sent`, `mail_result`, `mail_changed` | Mail delivery, inbox/body observations, sends and server-confirmed changes |
| `party_invite`, `party_invite_sent`, `party_invite_declined`, `party_joined`, `party_updated`, `party_leader`, `party_left`, `party_result` | Nearby invitations and group membership or result changes |
| `party_member_changed` | Party stats for the character or a currently visible member only |
| `raid_target`, `raid_targets` | A raid icon change or full set, filtered to currently visible units |
| `cinematic_skipped` | A new character's intro cinematic was skipped |
| `teleported` | The server moved the character |
| `movement_speed_forced`, `movement_flag_forced` | The server changed movement speed, root, water-walk, hover or fall state |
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

`max_yards` bounds the route to one travel segment and returns `partial` with
the remaining planned distance when the destination is beyond that budget.
Set `pathfind=False` for a short straight-line move over known geometry, such
as stepping from a dock onto an observed transport deck.
Incoming attacks remain client observations in the journal; combat- and
threat-aware movement belongs to the new runtime rather than the protocol
client.

Incoming batched movement messages are unpacked and handled in order, just like
individual updates. Creature stop messages clear their announced motion.

The server can also force a speed change or a movement state such as root,
water-walk, hover or slow-fall. The client applies the new state and sends the
matching acknowledgement with its current movement block. A forced run-speed
change (for example Daze) is integrated into the current route from the moment
it arrives, so the character does not jump backward or forward. A root wakes
and interrupts local route progress immediately, clears the moving flags, and a
new `move_to` waits for the unroot before sending another movement start.
Missing these acknowledgements or moving while rooted makes VMaNGOS report the
character to its movement anticheat.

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
The `Botting` heuristic is excluded from that failure because it measures a low
turn-packet ratio over five minutes, which an intentionally scripted path
follower produces even while moving normally. Physical movement checks still
fail the test.

### Knowing the server applied a move

The server handles movement in a separate queue from everything else and
answers none of it, so there is no way to wait for "the server has handled my
movement". `client.sync()` waits for chat, queries and other world messages
only. To check a move, check its effect: another client seeing it, or the
saved position after `saveall` (tests poll for it). For the same reason,
`logout()` and `close()` wait until a second has passed since the last movement
message, or the server could save the character a few steps short.

## Combat and loot (M2)

The client exposes controls for the runtime and skills to compose; it does not
choose targets, chase enemies or run a combat rotation. The new runtime will be
built on these primitives.

```python
# Choose a unit from the objects this client can currently see.
unit = client.objects.get(guid)
pos = unit.current_position()
await client.move_to(pos.x, pos.y, pos.z)
await client.face(guid)
await client.target(guid)  # None clears the selection
await client.attack(guid)  # starts autoattack; does not wait for a kill
await client.stop_attack()

client.spells  # IDs supplied by the server's spellbook
await client.cast(spell, guid)  # explicit visible unit target, or None for self

# After the creature dies, approach it and open its loot window.
window = await client.loot(guid)
if window["result"] == "opened":
    await client.loot_money()
    for item in window["items"]:
        await client.loot_item(item["slot"])
    await client.release_loot()
```

Controls return dictionaries with a `result`; failures also carry a `reason`.
`face` and `target` return `sent`, since the server does not acknowledge them.
`attack` returns `started` on the server's acknowledgement; later swing errors
(such as `notinrange` and `badfacing`) go into `action_failed` in the journal.
`cast` waits for launch (`launched`) or a failure such as `bad_targets`,
`out_of_range` or `no_power`. A launch can still miss or resist; its hit/miss
list and later damage are separate journal observations. Unknown spells are
rejected using the received spellbook, since the server silently ignores them.

The cast timeout defaults to 15 seconds. `timeout` means no matching response
was received; it does not cancel a cast or queued next-swing ability. Cancelling
the awaiting coroutine also does not undo an action already sent to the server.

Looting opens a window containing `guid`, `gold` (copper) and `items` with slot,
item ID, count, display ID, random suffix/property and slot type. Items and money
are collected explicitly and confirmed by the server; inventory failures go
into the journal. The current window is also available as `client.loot_window`.
This version supports individual creature loot; group rolls and master loot
are not implemented yet.

Unit observations now include health, mana, rage (in tenths of a point), energy,
unit flags, NPC flags and dynamic flags, only as received. Other units' health remains a
percentage. `unit_changed` retains changes between calls, including deaths.

## Quests and gossip (M2)

The client reads NPC dialogue and quest menus from the server. It can open a
quest's details, accept it, request the turn-in/reward screen, choose a reward
or abandon it. It does not choose a quest, solve objectives or travel to the
NPC automatically.

```python
await client.talk_to(npc_guid)  # approach the NPC first
client.dialog  # the current screen and its kind
await client.quest_details(npc_guid, quest_id)  # a quest already seen in a menu
info = await client.quest_info(quest_id)  # text and numerical objectives
await client.accept_quest(npc_guid, quest_id)
client.quest_log  # this character's active quests

# After satisfying the objectives and approaching the turn-in NPC:
screen = await client.complete_quest(npc_guid, quest_id)
if screen.get("kind") == "offer_reward":
    await client.choose_reward(npc_guid, quest_id, choice=0)

await client.abandon_quest(quest_id)  # removes an active quest
```

`talk_to` opens the server's gossip, quest list, quest details, required-items
or reward screen. Gossip includes its text variants and visible `options`;
`select_gossip(npc_guid, option_id, code=None)` selects a received option that
leads to another dialogue screen. Merchant stock and transactions use the vendor
controls described below. `quest_status(npc_guid)` queries the NPC's quest marker. NPCs
must be visible, and interactions still require the game's normal range.
Quest-giving game objects use the normal game-object interaction packet.
The result includes both the server status and a normal-client marker name such
as `yellow_exclamation`, `gray_question_mark` or `yellow_question_mark`. Once a
status has been received, `client.nearby()` includes `quest_status` and
`quest_marker` on that object until the client's observations are reset.
When a completed quest first returns the required-items screen,
`complete_quest()` advances that protocol step automatically to the reward
offer. An incomplete quest remains on the `request_items` screen with
`completable == "not_completable"`.

`quest_info` only queries IDs already received in a menu or in the character's
quest log. Its data comes from the same query a real client makes, including
text, objective counts and rewards. `client.quests` keeps this received data;
it contains no server database or quest-location lookup. Whenever the quest log
changes, the client automatically requests `quest_info` for active quests that
do not yet have cached template data, as a real client does when opening its
journal. An explicit `quest_info` call still requests fresh data.

`quest_log` maps quest IDs to the received slot, four kill/object counters,
completion/failure flags and timer. It is reconstructed from this character's
object updates, including on login. Item credit is also journaled as the server
sends it. Acceptance and abandonment wait for the log to actually change;
reward selection waits for the server's reward notification. Actions return a
`result`, and failures a `reason`; a server that gives no reply yields `timeout`.

### Readable world objects

The client reads plaques, signs, books and other readable game objects through
the same messages as the normal UI. A game-object query supplies the object's
type and template data; readable objects carry their first page ID there. When
the character is within interaction range, `read_object(guid)` asks the server
for that observed page. `read_page(page_id)` accepts only page IDs previously
received from a template or a returned page chain.

```python
result = await client.read_object(sign_guid)
result["text"]
if result["next_page_id"]:
    next_page = await client.read_page(result["next_page_id"])
```

A vanilla server normally returns the whole next-page chain from one page
query. The client caches every received page in `client.page_texts`, records a
`page_text` journal event for each, and updates `client.readable` to the current
object and page. Reading is restricted to visible game objects within six yards
and to page IDs the server has already disclosed to this client; neither the
client nor the player API queries server templates or page tables directly.
`PlayerAPI.snapshot()` includes detached `readable` and `page_texts` values, and
`PlayerAPI.read_object` / `read_page` expose the controls.

### Phase 1 quest API

`PlayerAPI(client)` wraps a logged-in client for scripted play.
`snapshot(radius=50)` returns detached data for the character, nearby observed
objects, current dialog and readable page, known quests, and active quest log.
The radius limits objects the client has already received. Convert the observed
hex GUID with `int(unit["guid"], 16)` before passing it to an interaction method.
`snapshot()["character"]["location"]` resolves the character's current zone and
sub-zone from its live position and the local terrain area data on every read.
It therefore remains accurate after leaving and re-entering a terrain-backed
sub-zone such as Fargodeep Mine without relying on a first-entry exploration
event.

`events(kinds, since=..., until=...)` reads detached entries from the in-memory
journal. Time filters are inclusive Unix timestamps in seconds. Movement and
quest actions use the client's structured results, including failure reasons.

Run the Northshire delivery baseline against the local server with the setup
in [server-setup.md](server-setup.md).

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest -n 0 tests/server/test_m2_quests.py::test_northshire_delivery_baseline
```

The script observes and controls a fresh character through `PlayerAPI`. The
test checks the saved quest reward and XP. The disposable-account fixture
deletes the account afterward.

### Phase 1 single-kill baseline

The *Sarkoth* baseline starts a disposable level 6 orc rogue near Hana’zua.
The fixture sets the level and starting position. The script accepts the quest,
finds and fights Sarkoth, takes the claw from his loot window, and returns to
claim the reward. It uses the normal `face`, `attack`, `cast`, and loot controls.
The test checks the saved quest reward and XP.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest -n 0 tests/server/test_m2_quests.py::test_sarkoth_single_kill_baseline
```

### Phase 1 rendezvous API

The player snapshot also includes party membership and pending invitations.
Members' live details follow the client's visibility rules. Players use
`say` and read local speech in the journal. Use `whisper(recipient, message)`
to reply privately by character name. `invite` takes a visible player's
GUID and enforces /say range. `accept_invite` responds to a pending invitation.

The Northshire rendezvous baseline gives the two characters each other's names.
Each walks to Deputy Willem, discovers the other through nearby observations,
and exchanges /say messages before forming a party. The test verifies party
membership in the server database.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest -n 0 tests/server/test_m2_parties.py::test_northshire_rendezvous_baseline
```

## Mail (M2)

Mail is available at a visible mailbox (`gameobject_type == 19`) within five
yards. Each character sees only its own inbox. Text IDs cannot be queried
directly: `read_mail` takes the ID of a letter already received in that inbox.

```python
inbox = await client.mailbox(mailbox_guid)
for letter in inbox.get("mails", []):
    text = await client.read_mail(letter["id"])
    # text includes the sender, subject and body; reading requests a read mark.

await client.send_mail(mailbox_guid, "Recipient", "Subject", "Letter body")
await client.delete_mail(mail_id)
await client.return_mail(mail_id)
```

`send_mail` waits for the server's result, including failures such as
`not_enough_money`, `recipient_not_found` and `cannot_send_to_self`. It costs
the normal postage (30 copper). Subject/body limits are 64/500 UTF-8 bytes.
Optional `money=`, `item=` (an owned item GUID) and `cod=` use the normal game
mechanics; `take_mail_money(mail_id)` and `take_mail_item(mail_id)` collect
attachments with a server acknowledgement. Ordinary text mail is delivered
immediately. Money/item attachments follow the server's delivery delay, one
hour in the current configuration. These delays are not accelerated by tests.

The inbox is also exposed as `client.mails`, keyed by mail ID. Sender names are
resolved with the normal name queries. Inbox `checked` is a flag mask, not a
timestamp. Reading requests a read mark but does not invent an acknowledgement;
refresh the inbox to observe it. Mail changes are saved separately from a
character's `saveall`; live tests check the refreshed server inbox and, after
disconnect, the saved deletion. Template-based system-mail bodies require client
DBC text support and currently return `template_text_unavailable`.

Mail text, subjects and observed sender names are retained in the journal.
Test characters and postage obey the economy-neutral setup rule (R28).

## Items (M2)

`client.inventory` lists the item and container objects this client received,
with their entry, type and observed stack count. The server does not send a
bag/slot pair on the item itself: the client derives it from the item GUIDs in
the player's equipment, backpack and bag-slot fields, then from the slot fields
of each observed container. `CMSG_USE_ITEM` is built from that derived position.

`await client.use_item(guid, target=None, spell_index=0)` accepts only an item
currently found at one of those positions. An optional target must currently
be a visible unit. The client waits for the first concrete server outcome:
`SMSG_SPELL_START` or `SMSG_SPELL_GO` from this character, an inventory failure,
or a spell failure with its reason. A successful call has not necessarily waited
for a cast or the spell's effect; stack and charge changes arrive later through
ordinary item updates and appear as `item_changed` events plus the next
`client.inventory` snapshot.

Bag and slot constants follow the 1.12 protocol: bag 255 is the equipment or
backpack directly on the player, bag slots 19 through 22 identify equipped
containers, and items in a container use that bag slot plus the container's own
zero-based slot. The client exposes GUIDs and counts rather than raw slots.

`await client.destroy_item(guid, count=None)` resolves the item to a backpack or
equipped-bag slot and sends `CMSG_DESTROYITEM`; it refuses equipped items and
waits for the observed item removal or stack reduction.

`client.equipment` returns the 19 equipment slots in normal paperdoll order,
with `slot`, `slot_name`, GUID, entry, stack count, durability and any received
item metadata. `await client.equip_item(item_guid, slot=None)` equips a carried
item. Without a slot it sends `CMSG_AUTOEQUIP_ITEM` and waits for the server to
choose the destination; with a slot it sends `CMSG_SWAP_ITEM` to that exact
equipment position. `await client.unequip_item(item_guid)` moves an equipped item
into the first empty backpack slot, or into an empty slot in an equipped bag
when the backpack is full. Equipment moves wait for the server's item-position
update and return failures such as `item_cant_be_equipped`.

`await client.sell_item(guid, vendor=None, count=None)` sends `CMSG_SELL_ITEM` with the vendor and item
GUIDs. When `vendor` is omitted it chooses the nearest visible creature marked by
the server's vendor NPC flag. The client accepts both error responses and a
successful inventory/money update and records the observed sale in the journal.
Creature observations include `is_vendor` so callers can query
`client.nearby()` and filter on `is_vendor` rather than hard-coding NPC names.

Owned item observations include `durability`, `max_durability` and `broken`
from the client's item update fields; `item_changed` journal events carry the
same values. Creature observations also include `can_repair` from the server's
repair NPC flag. `await client.repair_items(vendor=None)` sends
`CMSG_REPAIR_ITEM` with a zero item GUID to repair every damaged item the server
can afford, while `await client.repair_item(guid, vendor=None)` targets one
owned item. Both require a visible repairer within 5 yards, wait for observed
durability increases and coin spend, and return the repaired/remaining items
and `money_spent`.

When an item or container object appears, the client also sends the normal
`CMSG_ITEM_QUERY_SINGLE` request once per item entry and caches the server's
name, quality, type, level requirements and display ID. This metadata is derived
only from server replies (R4). `client.inventory_view` arranges the observed
equipment, backpack and equipped-bag slots for dashboard telemetry;
`client.inventory` keeps the owned item list and GUIDs.

### Phase 1 combat and recovery baseline

`PlayerAPI.snapshot()["character"]` reports the server's combat state through
`UNIT_FLAG_IN_COMBAT`, and `PlayerAPI.target()` / `stop_attack()` expose the
ordinary targeting and auto-attack controls. The live combat-recovery scenario
starts a disposable injured level-1 warrior with exactly one Minor Healing
Potion and one class-12 quest item, Clara's Fresh Apple. Both temporary items
are supplied to that character and consumed through their normal item-use
spells (R28).

The scenario chooses two currently spawned Kobold Vermin from the client's own
visible objects. It engages and fights the first, uses the healing potion while
`in_combat` is true, and verifies both the health gained and the saved inventory
consumption. It then engages the second Kobold to create a real two-attacker
pull, retreats in grounded 10-yard legs until the authoritative combat flag
clears, waits for the server to process `MSG_MOVE_STOP`, and uses the
quest-class item out of combat. Sampling covers health, position and combat
state every 0.25 seconds with periodic saved character checks; the final
assertions verify the quest item's recovery effect, both consumptions, saved
database health and zero money. The disposable account and any remaining items
are removed at teardown.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 \
  tests/server/test_m2_combat_recovery.py
```

When the character becomes a ghost, the client automatically sends
`MSG_CORPSE_QUERY` and caches the server's corpse marker.
`PlayerAPI.snapshot()["corpse"]` includes its map and position plus
`distance_yards` when it is on the current map. `release_spirit()`,
`reclaim_corpse()` and `spirit_heal()` remain explicit agent choices; querying
the corpse location is not an agent API step.

### Phase 1 vendor baseline

`PlayerAPI.list_vendor_stock(vendor)` opens a visible merchant within 5 yards.
Each row includes the item entry, name when received, available stock, copper
price per bundle, and bundle size. Unlimited stock is represented by `None`.
`buy_item(vendor, entry, bundles=1)` buys from the open catalogue and returns
the server-confirmed item count. Use `sell_item(item_guid, vendor, count=None)`
to sell a carried stack or part of a stack. The player snapshot exposes copper
and the items currently equipped or in the character's bags. Its `buyback`
list contains the sold stacks and prices reported by the server.
`buyback_item(item_guid, vendor)` repurchases a stack from that list and waits
for the observed inventory update, including when it merges into another stack.

The baseline buys one bundle of water from Brother Danil, receives a server
rejection when attempting a second purchase without funds, then sells and
buys back either part or all of the bundle. The test verifies the saved
balance and inventory at each step. The disposable-account fixture gives the
character 25 copper for the purchase and removes the items at teardown.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest -n 0 tests/server/test_m2_vendor.py
```

### Phase 1 trainer baseline

Creature observations include `is_trainer` from the server's trainer NPC flag.
`PlayerAPI.spellbook()` returns the names, ranks, descriptions and resource costs
of the spell IDs this character received from the server. The player snapshot
includes the same table under `spellbook`.

`PlayerAPI.list_trainer(trainer)` opens a visible trainer within 5 yards. Each
offer contains the trainer's offer ID, name and rank when client DBC data is
available, state (`available`, `unavailable` or `known`), copper price, level
and skill requirements, required spells, and whether the offer is a primary
profession first rank and can currently be learned.
`PlayerAPI.train_spell(trainer, offer)` buys an offer from the last list opened
for that trainer. It waits for `SMSG_TRAINER_BUY_SUCCEEDED` or
`SMSG_TRAINER_BUY_FAILED`; server failures such as `unavailable`,
`not_enough_money` and `not_enough_skill` are returned as structured reasons.

In 1.12, an offer ID identifies the trainer's teaching spell and can differ from
the castable spellbook ID. For example, Brother Sammuel's Devotion Aura offer is
`1875`, which teaches spellbook spell `465`. The `spell_learned` journal event
and `spellbook()` expose the castable ID after training.

The baseline opens Brother Sammuel's trainer screen on a disposable level-4
paladin, verifies the available abilities and requirements, and trains Devotion
Aura, Blessing of Might and Judgement. The fixture funds exactly their 210
copper total; the normal training fees consume it, and tests verify the saved
spellbook rows and zero balance before teardown removes the account.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest -n 0 tests/server/test_m2_trainer.py
```

### Phase 1 equipment baseline

The equipment baseline uses a fresh human warrior's normal starting gear. The
script unequips `Recruit's Pants`, confirms the server rejects placing them in
the head slot, equips them back automatically, then unequips and explicitly
equips the `Worn Wooden Shield` in the off-hand slot. The test verifies each
intermediate equipment position in the saved server database. It injects no
money or items and removes the disposable character at teardown.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest -n 0 tests/server/test_m2_equipment.py
```

### Phase 1 innkeeper and Hearthstone baseline

Creature observations include `is_innkeeper` from the server's innkeeper NPC
flag. The client records its home bind from `SMSG_BINDPOINTUPDATE` as
`client.home` (also exposed as `snapshot()["home"]`), including map, area,
rounded position and the confirming binder once bound.

`PlayerAPI.bind_home(innkeeper)` sends `CMSG_BINDER_ACTIVATE` for a visible,
living innkeeper within 5 yards and waits for `SMSG_PLAYERBOUND` from that NPC.
`PlayerAPI.use_item(item_guid)` exposes the normal item-use control, including
Hearthstones and quest items. A Hearthstone cast completes through the normal
spell-start, cast-time, spell-launch and teleport observations; the client's
position is updated when the server acknowledges the near teleport.

The baseline starts a disposable human warrior beside Innkeeper Farley in
Goldshire, binds home, verifies the saved `character_homebind` row, walks 10
yards away, and uses the starting Hearthstone. It waits for the teleport back to
the bound position and verifies the saved cooldown row for spell `8690`. No
money or items are injected, and teardown removes the account.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest -n 0 tests/server/test_m2_hearthstone.py
```

### Phase 1 talent baseline

`PlayerAPI.talents()` reads the local 1.12.1 `Talent.dbc`, `TalentTab.dbc` and
`Spell.dbc` files and returns the character class's observed talent trees. The
result includes available, spent and total talent points; each tab's spent
points; and every talent's tier, column, current rank, maximum rank, rank spell
IDs, effects, prerequisites, required points in the tree and current
`can_learn`/`blocked_reasons` state. `snapshot()["talent_points"]` provides the
small available/spent/total summary for polling loops.

`PlayerAPI.learn_talent(talent, rank=None)` requests the next rank through
`CMSG_LEARN_TALENT`, waits for the corresponding `SMSG_LEARNED_SPELL`, and
reports the updated available points. Client-side prerequisite checks come from
the static client data and the spellbook the server supplied; the server remains
authoritative for the actual purchase.

Choosing the class trainer's unlearn option through `talk_to` and
`select_gossip` returns a `talent_wipe_confirm` screen with the server-quoted
copper cost. `PlayerAPI.confirm_talent_respec(trainer)` sends
`MSG_TALENT_WIPE_CONFIRM` and waits for the server to restore the free talent
points, then removes the known talent rank spells from the local spellbook.

Two live baselines cover this flow. A disposable level-10 warrior spends its
earned point on Improved Heroic Strike and verifies the saved spell row. A
second warrior, funded with exactly the 1-gold respec fee, spends a point and
respecs at Lyria Du Lac; the normal server sink consumes the fee, the talent is
removed, and the point returns. Both accounts are deleted at teardown.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest -n 0 tests/server/test_m2_talents.py
```

### Phase 1 auction house baseline

Creature observations include `is_auctioneer` from the server's auctioneer NPC
flag. `PlayerAPI.open_auction(auctioneer)` opens the house and records the
current house in `snapshot()["auction"]`. `list_auctions(auctioneer, name=...,
start=...)` browses or searches the catalogue, including item names resolved by
the normal client item-query exchange. `list_my_auctions` and
`list_bid_auctions` return the owner's and bidder's listing pages.

`sell_auction_item(auctioneer, item_guid, starting_bid, buyout, duration)` lists
a carried item; `duration` uses the client's three choices in minutes
(`120`, `480`, `1440`) and the result reports the observed `deposit_paid`.
`bid_auction(auctioneer, auction_id, price)` places a bid or buys out the
listing when the price reaches its buyout; the result distinguishes
`bid_placed` from `bought_out`. `cancel_auction(auctioneer, auction_id)` removes
an owner listing. Owner and bidder notifications and raw command results are
journaled as they arrive.

The live baseline uses two disposable human characters at Auctioneer Jaxon in
Stormwind. The seller lists a starting `Worn Shortsword` at a 50-copper bid and
100-copper buyout (1-copper deposit), lists and cancels the starting jerky stack,
and the buyer searches, bids 50, then buys out for 100. Both walk to the nearest
mailbox and collect the server's auction mails: the buyer receives the sword and
the seller receives the canceled jerky plus 96 copper proceeds after the normal
5-copper auction cut. The test verifies the saved balances and auction rows;
all funded copper remains on disposable accounts, with the cut consumed by the
server and the remaining value deleted at teardown.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest -n 0 tests/server/test_m2_auction.py
```

### Phase 1 flight path baseline

Creature observations include `is_flightmaster` from the server's flight master
NPC flag. `PlayerAPI.flight_map(flightmaster)` queries the nearest-node status
and returns only the nodes marked known by the server's taxi mask, plus direct
destinations from that flight master. Client DBC data labels those observed
nodes and routes with names, positions, fares and estimated flight durations;
the API does not expose an unvisited world-wide route graph. The current map is
exposed in `snapshot()["flight"]`.

`PlayerAPI.fly_to(flightmaster, destination_node)` activates a known route from
the open map and waits for the server's arrival teleport, returning the source
and destination nodes, fare and observed coin spend. The baseline starts a
disposable human beside Dungar Longdrink with the Stormwind and Sentinel Hill
nodes known, discovers the route from the server mask, pays the exact 110-copper
fare consumed by the flight sink, and verifies the saved arrival position and
zero balance. It is opt-in because the flight takes about 72 seconds.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_flight_paths.py
```

For a watched run, add `--watch-scenario -s`.

### Phase 1 road baseline

The client loads prebaked road geometry lazily from
`WOWSWARM_DATA_DIR/mangosd/extracted-data/roads/<map>.roads.json.gz`. The files
contain only segments, junctions and a tile index, with no destination names or
preloaded travel connections. Build them after extracting the client data:

```sh
scripts/server roads
```

`nearby_roads(radius=50)` returns the local road segments, nearest point,
distance, bearings, junctions and endpoints; `snapshot()["roads"]` carries the
same observation. `follow_road(heading=None, max_yards=50,
stop_at_junction=True)` follows nearby road geometry in the requested direction
and stops at the next junction by default. Passing `stop_at_junction=False`
continues along the straightest branch. Both methods resolve the route through
the normal navigation service and move the character with the ordinary ground
movement controller.

`travel_road_to(x, y, z=None, max_yards=None)` takes observed world coordinates,
snaps the character to nearby connected road geometry, and follows that route
before allowing an off-road approach to the destination. The lead-in is
important for settlement departures: the character may begin at an innkeeper
away from the road, walk to the connected road, follow it, and then leave it
near the destination for the final approach. The action accepts no destination
names or route graph, so travel knowledge remains the caller's observation
(R4, R6b, R27). The result includes the road distance, segment count,
entry/exit points, off-road distances and distance to the requested goal. Road
travel records `road_started`, `road_finished` and `road_failed` journal events.
Locally visible segments enter the client's travel graph as bidirectional
`road_visibility` connections, and a completed follow or `travel_road_to`
outcome promotes the traversed start-to-end points to a verified
`road_following` connection with its actual length.

To audit repeated road stops, pass one or more trace directories or
`client.jsonl` files to the road audit. Use private storage for the report and
the terrain overlays.

```sh
uv run --with mpyq --with numpy --with scipy --with scikit-image \
  python scripts/audit-roads.py "$TRACE_DIR" --data-dir "$WOWSWARM_DATA_DIR" \
  --output "$PRIVATE_AUDIT_DIR" --min-stops 1 --graph-candidates
```

The report counts stops by endpoint and agent. Each overlay shows the original
road paint and the baked graph. The report records navmesh paths for the
trapped branch and nearby endpoints. `--compare-roads` replays approaches on a
staged bake. A graph-wide scan optionally lists short
spurs and facing endpoints. An endpoint pair needs a continuous road corridor
and a local mesh crossing before it is suitable for a reviewed connection.

Use `--rank-spurs 12` to score short spurs across both maps and check the top
12 per map on the navmesh. The shortlist puts recorded stops first, then ranks
the candidates by paint coverage, distance to the painted edge, and support for
the through road. It saves a contact sheet per map for quick inspection. The
score prioritizes review. A walkable surface can still be the wrong branch,
and a genuine short lane can look like a spur in the texture.

The private rating page shows a close-up road overlay, unmarked road paint,
and the full in-game zone map for each shortlisted spur. Prepare it from the ranked audit and the matching road bake.

```sh
uv run --with mpyq --with numpy --with scipy --with scikit-image \
  python scripts/review-roads.py prepare "$PRIVATE_AUDIT_DIR/audit.json" \
  "$PRIVATE_REVIEW_DIR" --data-dir "$WOWSWARM_DATA_DIR" --road-dir "$STAGED_ROADS"
python scripts/review-roads.py serve "$PRIVATE_REVIEW_DIR" \
  --host "$LAN_IP" --allow-network "$LAN_CIDR"
```

The review directory contains the per-case images and SQLite ratings. The queue
can export them as JSON for the next repair review.

To map every short dead-end branch by length, run
`scripts/spur-atlas.py --data-dir "$WOWSWARM_DATA_DIR" --output "$PRIVATE_REVIEW_DIR/atlas"`.
The atlas measures each branch from tip to first junction. Its default cutoff
is 12 yards. Open `/atlas/` on the private review server for the continent
overview and full-size zone maps.

Store reviewed edits in a private `road-repairs.json`, keyed by string map ID.
A `remove` entry has the baked segment's `points` in world coordinates. A
`connect` entry has the two `endpoints` of a verified gap up to 24 yards.
Include the evidence for each edit in its `reason`. Stage the edits against
the existing bake before publishing.

```sh
roads="$WOWSWARM_DATA_DIR/mangosd/extracted-data/roads"
uv run --with mpyq --with numpy --with scipy --with scikit-image \
  python scripts/bake-roads.py "$WOWSWARM_DATA_DIR/mangosd/client-data/Data" \
  "$PRIVATE_AUDIT_DIR/corrected" --repair-existing "$roads" \
  --repairs "$PRIVATE_AUDIT_DIR/road-repairs.json"
```

Rebakes apply `road-repairs.json` placed beside the private road files.
Edits require exact matches to the baked geometry. A stale entry fails the
bake for that map so it can be reviewed against the new geometry.

A full bake applies the reviewed edits, then removes terminal branches under
12 yards in one pass. It measures the complete chain from the end back to its
first junction. The cutoff can be changed with `--prune-terminal-branches-under`.
For already baked data, use the flag with `--repair-existing` and the unpruned
source. A map records its cutoff so the same bake cannot be trimmed again.

A private `road-connectors.json` beside the baked maps applies after pruning.
Each entry identifies the old segment polylines and the original endpoints,
with an optional replacement path. Connector edits must preserve connectivity
between the old endpoints. Use `--connectors` with `--repair-existing` to stage
the same edits on a matching bake.

A private `road-junctions.json` applies after connector repairs. It can split
an edge at an exact, reviewed anchor to add a mesh-tested link or remove the
redundant span of a same-surface overlap. The baker rejects an edit if it
would split an existing road component.

The live baseline launches five disposable, race-matched characters from ten
distinct innkeepers. Each character follows one of five road routes across an
adjacent-zone boundary: Elwynn Forest to Westfall, Tirisfal Glades to Silverpine
Forest, Mulgore to The Barrens, The Barrens to Durotar, and Darkshore to
Ashenvale. The scenario samples every character at 0.5-second intervals and
verifies the off-road departure, road adherence through the middle of the
trip, the off-road turn to the destination innkeeper, each zone transition,
journal events, and saved database positions. It changes only level, health and
power on the disposable characters, with no money or items (R28). It also
verifies that each character's travel graph contains locally observed road
segments and exactly one verified road-following connection matching the live
traversed distance.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_road_travel.py
```

Add `--watch-scenario -s` only when you want to watch the run in the viewer.

### Phase 1 professions baseline

Profession metadata comes from the local 1.12.1 `SkillLine.dbc`,
`SkillLineAbility.dbc`, `Spell.dbc` and `Lock.dbc` files; the server remains the
source of truth for learned spells, skill values, pooled world nodes, loot and
the outcome of every crafting or gathering action.

`PlayerAPI.skills()` reads the character's server-supplied skill slots from
`PLAYER_SKILL_INFO_0_SKILL_0`: each slot pairs a low-16-bit skill ID with its
step, and the paired value field carries the current value and maximum.
`PlayerAPI.professions()` returns the category-11 profession skills plus the
secondary skills First Aid, Cooking and Fishing. `recipes()` and
`recipe(recipe_id)` expose known recipes with their reagents, output items,
difficulty, `can_craft` and `missing_reagents` computed from the current
inventory and skill values.

`PlayerAPI.track(skill_id)` activates the Classic gathering tracking ability:
Find Herbs for Herbalism and Find Minerals for Mining. It sends the learned
spell through `CMSG_CAST_SPELL` and waits until the client receives the matching
`PLAYER_TRACK_RESOURCES` player update field, so the result proves the minimap
tracking state is usable rather than merely an aura row in the database.
`PlayerAPI.snapshot()["tracked_resources"]` exposes the observed mask together
with explicit `herbs` and `minerals` booleans. `PlayerAPI.tracked_nodes(radius)`
intersects that active bit with the visible resource nodes' `Lock.dbc` entries
and returns `herbs` or `minerals` nodes with their distance and required skill;
`snapshot()["tracked_nodes"]` exposes the same view. The server still sends
nodes through normal object visibility updates, as it does for the 1.12.1
client, which uses the resource bit to draw the minimap icons. Skinning and
Fishing have no tracking abilities in 1.12.1.

`PlayerAPI.craft(recipe_id)` validates the known recipe, skill and reagents,
then sends `CMSG_CAST_SPELL`. It waits for the server's cast result and verifies
the resulting reagent consumption, output items and profession skill-up before
returning `crafted`, `missing_reagents` or another structured server reason.

`PlayerAPI.gather(node_guid)` accepts only a visible gathering game object. It
reads the object's server-supplied template and lock data, chooses the matching
known Herbalism or Mining open-lock spell, checks the node is in range, sends
`MSG_MOVE_SET_FACING` toward the node, then sends `CMSG_CAST_SPELL` with a
game-object target and waits for `SMSG_LOOT_RESPONSE`.
Transient failures stay explicit: a random low-skill failure returns
`try_again`, and a hostile hit during the five-second cast returns `interrupted`
or `interrupted_combat`. Interrupt notifications use `SMSG_SPELL_FAILURE`'s
packed GUID wire layout, so they are parsed instead of timing out. The caller
can observe recent attackers, clear them, wait out combat and retry the same
node.

`PlayerAPI.skin(corpse)` checks for a looted, in-range beast corpse and a known
Skinning spell, then opens the skinning loot window. `disenchant(item)` casts
Disenchant with an item target and returns the generated enchanting materials.
`fish()` casts the learned Fishing spell, waits for the owned type-17 bobber and
its splash animation, uses the bobber, and returns the catch loot window.
`turn(heading)` sets the character's facing without requiring a visible unit
target, which supports fishing toward water and precise gathering approaches.

The Herbalism/Alchemy baseline trains both professions on a disposable human
warrior, activates Find Herbs, buys one five-vial bundle, discovers active
pooled Silverleaf and Peacebloom spawns in Elwynn Forest, gathers both while
sampling health, combat state, money, tracked resource mask, inventory and skill
values, and crafts a Minor Healing Potion. A disposable Druid supplies rank-six
Thorns through the normal spell protocol. When a hostile mob interrupts a gather
or dazes the runner, the scenario clears combat, returns to the same node and
retries with the character visibly facing it. Database assertions cover money,
skills, learned spells, active tracking and Thorns auras, and inventory.

`tests/server/test_m2_all_professions.py` covers the remaining primary and
secondary professions with disposable characters and normal game actions:

- Skinning and Leatherworking: fights live Mangy Wolves, loots their corpses,
  retries orange-skill skinning attempts, crafts leather and a Light Armor Kit.
- Tailoring and Enchanting: bolts linen, disenchants an uncommon robe with an
  item target, loots the materials and crafts a Runed Copper Rod.
- Mining: activates Find Minerals, repeatedly mines the same active Duskwood
  Copper Vein with a Mining Pick until it depletes, returns to a forge,
  smelts one Copper Ore into a bar and verifies any remaining ore.
- Blacksmithing, Engineering, First Aid and Cooking: train at their city
  trainers, craft a starter recipe through the real focus requirement (the
  cooking scenario moves to a live campfire), and verify consumed reagents.
- Fishing: trains at Lee Brown, equips a Fishing Pole, turns toward the
  Goldshire pond, waits for the bobber splash, retries failed hooks and loots a
  catch while verifying the Fishing skill-up.

Every scenario samples character health, map, money, combat flags, professions,
tracked resources and inventory during the run, then verifies the saved server
database rows. Temporary items are used only on disposable characters and are
consumed by normal profession sinks or removed with the temporary account under
R28.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_professions.py
```

Add `--watch-scenario -s` to watch the character in the graphical viewer.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios --watch-scenario -n 0 -s \
  tests/server/test_m2_all_professions.py
```

### Phase 1 scheduled-transport baseline

Moving boats and zeppelins are server-created game objects with
`GAMEOBJECT_TYPE_MO_TRANSPORT` (`15`). Their create update carries the
server's path progress in `MovementBlock.transport_progress_in_ms`. The client
reconstructs the route from the local 1.12.1 `TaxiPathNode.dbc` and the
transport's game-object template fields (path id, speed and acceleration).
The resulting period matches the server/client transport period to the
millisecond; no server schedule or route table is loaded.

`PlayerAPI.transports()` observes the transport objects currently present on
the character's map and returns their current phase, computed position,
period, stopped state, next stop and remaining dock wait. The same status is
available for one transport through `transport_status(guid)`.
`transport_point(guid, local_x, local_y, local_z, local_orientation=0)`
converts a point in a transport's local frame into its current world position,
so a caller can walk onto an observed deck at a specific local spot.
`wait_for_transport_stop(entry, map_id=..., timeout=...)` waits for a named
transport entry to reach a dock on the requested map.

`PlayerAPI.board_transport(guid)` requires the transport to be stopped, on the
character's current map and within the server's boarding range. It sends a
movement heartbeat with `MOVEFLAG_ONTRANSPORT`, the full transport GUID and a
local deck offset derived from the character's actual dock position. While
aboard, the client sends movement heartbeats every 0.5 seconds carrying the
transport block and local deck offset, and updates the character's world
position from the transport schedule. The server applies the transport
transform and relays those heartbeats to nearby clients, so observers see the
passenger move with the vehicle. A passenger
`SMSG_NEW_WORLD` carries the local deck offset rather than a world position; the
client records that raw local value on the `teleported` event and reconstructs
the world position from the schedule before exposing it to the player API.
`PlayerAPI.leave_transport()` is allowed at a stopped dock and sends a normal
non-transport movement packet so the server removes the passenger.

The live baseline starts a disposable human beside Innkeeper Helbrek in
Menethil, binds home, walks to the dock, steps onto the open deck of Serenity's
Shore (entry `176310`), waits for and boards it, and rides to Auberdine
(`map 1`). It continually compares the character's health, map, world position,
transport phase and active ride against saved server positions, including
motion across both map legs. After arrival it walks off the deck, reaches
Innkeeper Shaussiy in Auberdine, binds home there, and verifies the final
character and home-bound database rows. No money or items are granted; the
temporary account is removed at teardown.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_transports.py
```

Add `--watch-scenario -s` to watch the ship and character in the graphical
viewer.

Type-11 tram and elevator objects do not use the `transports` table. Their
create update carries a server path-progress timestamp, and the client
reconstructs the local motion from `TransportAnimation.dbc`. The spawn frame
uses the game object's public quaternion fields and the same historical Y sign
flip that VMaNGOS applies; contiguous equal animation positions become dock
windows that can wrap across the period boundary. The same
`transports()`, `transport_point()`, `board_transport()` and
`leave_transport()` APIs work across both transport types.

The Deeprun Tram live baseline starts at Innkeeper Firebrew in Ironforge,
walks to the tram entrance, enters the tram map, waits for Subway entry `176081`
at the south station, steps onto its deck and rides through the tunnel to
Stormwind. It samples character health, map, world position and the car's
animated position continuously, checks the saved server positions move across
the full 2,400-yard tunnel and descend below `z = -90`, leaves at the north
station, exits to Stormwind, reaches Innkeeper Allison and binds home there.
No money or items are granted; the disposable character is removed at
teardown.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_deeprun_tram.py
```

Add `--watch-scenario -s` to watch the tram ride in the graphical viewer when
the viewer client is online.

### Phase 1 discovered travel knowledge (R6b, R8)

Every client starts with an empty `TravelKnowledge` store. It never imports
server topology, route tables or hidden world connections. Connections are
learned only from observations and outcomes received by this client:

- visible signpost and landmark objects (`world_sign`),
- readable travel text (`readable_text`),
- NPC gossip options and dialogue (`npc_gossip_option`, `npc_dialogue`),
- exact NPC map pins from `SMSG_GOSSIP_POI` (`npc_gossip_poi`),
- server exploration notices that locate an entered area (`area_discovery`) and
  create an `overland` edge from the previously observed terrain area,
- local road geometry when the road layer is loaded (`road_visibility`),
- flight-master maps (`flight_map`), the server's known-node mask and flight
  outcomes (`flight_outcome`),
- transport sightings, departures and arrivals (`transport_observation`,
  `transport_departure`, `transport_arrival`),
- area-trigger geometry and outcomes (`area_trigger_geometry`,
  `area_trigger_outcome`), and
- a character teleport matching its bound home (`character_teleport`).

`PlayerAPI.travel_graph(mode=..., verified_only=..., include_partial=...)`
returns detached connections and places with a summary by mode. Each
connection carries its source and destination endpoints (including whether
each endpoint is partial, named, positioned or full), directionality, costs,
schedules, requirements, direction hints, confidence, status (`clue`,
`observed`, `blocked` or `verified`), source names, queryable evidence, and
first/last/verified timestamps. `travel_connection(id)`, `travel_places()`, and
`snapshot()["travel"]` expose the same recorded state. Every material change
is also written to the journal as `travel_connection_learned`,
`travel_connection_updated` or `travel_connection_verified`.

`PlayerAPI.taxi_knowledge()` returns only nodes the server actually marked
known in `SMSG_SHOWTAXINODES`, with each node's name, map and position. Static
taxi catalog entries are not treated as unlocked knowledge. The generic
`plan_travel(destination, policy="fastest"|"cheapest")` API distinguishes an
unknown destination, a name-only clue whose coordinates are missing, a known
location with no discovered route, and executable routes. `travel_to(...)`
executes the selected route. Ground access, flight, boat, zeppelin, tram,
portal and personal-teleport steps can be composed into one trip, with
`fastest` ranking elapsed time and `cheapest` ranking monetary cost.

Pass `travel_knowledge_path=...` to `HeadlessClient` to persist the graph as
JSON as observations arrive. The file is replaced atomically, and a newly
constructed client loads it before connecting. `save_travel_knowledge()` and
`load_travel_knowledge()` support explicit export and import as well. Recency
uses wall-clock timestamps so it remains meaningful after a restart.

The live baseline uses three disposable characters. One sees only the Westfall
signpost and is refused by the planner. One walks into Westfall, returns by
Hearthstone, and executes the discovered road route without taxi knowledge.
One walks into Westfall, learns Sentinel Hill's taxi node from the real flight
master packet, and then uses the generic API for real flights in both
directions while the exact fares are consumed by the normal flight sinks. The
scenario also verifies a guard's exact `SMSG_GOSSIP_POI` map pin, samples client
and saved server state throughout, and reloads persisted taxi knowledge in a
fresh client.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_travel_graph.py
```

Run the flight, ship, tram and portal baselines as well to verify each modal
connection is promoted to `verified` when actually used. The ship, zeppelin
and tram baselines also compare planning before learning the transport route
with planning after the live connection is verified.

### Phase 1 portal and instance-entrance baseline

In 1.12.1, instance entrances and most world portals are area-trigger volumes
from the local client `AreaTrigger.dbc`. Those volumes contain only geometry;
destinations and requirements come from server responses rather than preloaded
tables.

Normal movement checks those client-known volumes. Crossing from outside to
inside sends `CMSG_AREATRIGGER` automatically. Only a crossing associated with
portal artwork produces `area_trigger_entered`. Repeated movement inside
does not resend it, and leaving
re-arms the trigger for a later entry. Exploration objectives, teleporters and
scripted triggers therefore work through ordinary `move_to()` without the script
knowing a trigger ID or coordinates. The server decides whether an entry
completes a quest, teleports the character, returns a requirement message or has
no visible effect.

The low-level `HeadlessClient` retains `nearby_area_triggers()` and
`enter_area_trigger()` for protocol tests and diagnostics. `PlayerAPI.nearby_portals()`
lists local visible portals matched to the client's own extracted portal art.
`enter_portal()` accepts a visible portal's ID. Invisible quest and inn triggers
are excluded. A server denial journals `area_trigger_denied`. A successful
automatic portal traversal journals
`portal_traversed` with source and destination maps and positions. `snapshot()`
exposes the last server requirement message.

The live baseline starts an under-level character inside the Stormwind
Stockades entrance trigger (a box volume) and verifies the server denies entry
with its level-15 message while leaving the character on map 0. A qualified
character walks 118 yards through Stormwind, discovers trigger 101 locally,
enters the Stockades automatically (map 34), verifies the saved database
position, walks through the exit trigger, and returns to Stormwind (map 0). No
money or items are changed.

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 tests/server/test_m2_portals.py
```

Add `--watch-scenario -s` to watch the character in the graphical viewer.

The static portal audit found no spawned type-22 `SPELLCASTER` game objects in
the configured world database; those templates are spell-created or scripted
effects such as mage portals and Lightwells. Static world and instance
entrances are represented by the area-trigger catalog that `PortalMixin`
already observes locally, so no additional static portal-object path is
required for Phase 1.

## Parties and raid targets (M2)

The client implements the in-person party rule (REQUIREMENTS.md R5a) on top of
the ordinary group protocol. `/say` reaches 25 yards. `invite(guid)` requires a
player GUID from the client's object set and within that range, so a caller
cannot name someone it has not seen. `accept_invite()` and `decline_invite()`
act only on an invitation this client received.

`SMSG_GROUP_INVITE` carries only a sender name, with no GUID. The client
resolves that name against players it currently sees within 25 yards. If there
is no such match, it sends `CMSG_GROUP_DECLINE` immediately and records no
journal event, so a remote invitation is unavailable to the agent.
`SMSG_GROUP_LIST` in this protocol excludes the receiving character; the client
adds its own already-known identity so `client.party` contains the complete
roster. Group-type and leadership changes are retained, while party chat is
not exposed by a client action.

The server sends party stats for members outside visibility and group-wide raid
target updates. The client accepts those packets so the connection stays in
sync, then drops hidden updates before they reach the journal. A visible
member's position comes from ordinary world objects; zone comes from a visible
party-stat update. When the member leaves the client's object set, cached health,
position and zone disappear from the party snapshot. Raid icons behave the same
way: an update or full set survives only for units currently in the object set.

## Libraries

- [`wow_srp`](https://pypi.org/project/wow-srp/) (Rust): SRP6 login and the
  header cipher.
- [`wow_world_messages`](https://pypi.org/project/wow-world-messages/): parses
  server messages. Its client-side writers have bugs (wrong header cipher,
  strings sized by characters), so client messages are built in
  `client/packets.py`, and the framing is ours too. A message that fails to
  parse is logged and skipped, without breaking the connection. Narrow readers
  in `client/combat.py`, `client/loot.py`, `client/mail.py` and `client/quests.py` correct the
  generated readers for combat hit bitmasks, cast success/failure branches,
  loot/reward item fields, quest faction widths and kill/quest XP branches.
  The mail writer also includes the final reserved byte omitted by the library.
  The party-stat reader also corrects the vanilla u16 zone, signed u16 position,
  and u32/u16 aura layouts, which the generated reader treats as newer fields.
  `client/world.py` also corrects the vanilla living-unit movement block to read
  the live `ONTRANSPORT` flag (`0x02000000`) and the full eight-byte transport
  GUID that VMaNGOS sends; the generated parser checks the obsolete
  `ON_TRANSPORT` bit and expects a packed GUID, which misaligns run speed and
  self-update fields during a transport map transition. The client retains its
  own received fields across `SMSG_NEW_WORLD` until the fresh self update
  arrives, matching how a normal client keeps character state through a
  loading screen.

## Tests

`tests/unit/client/` covers message layouts, parsing, objects and the journal.
`tests/server/test_m1_client.py`, `test_m2_navigation.py`, `test_m2_combat.py`,
`test_m2_quests.py`, `test_m2_mail.py`, `test_m2_parties.py` and
`test_m2_item_use.py` run real clients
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
- a starting warrior killing a creature, with the death seen by another client,
  XP and looted money saved in the database, and any dropped items saved in inventory
- a known spell returning the server's failure reason for a bad target
- a mage casting Frost Armor and the resulting aura being saved by the server
- accepting and turning in A Threat Within, with the reward and XP saved by the server
- abandoning a quest, with its removed status saved by the server
- a kill updating the quest log, journal and saved objective counter
- receiving an NPC's gossip text and options
- sending, receiving, reading and deleting a text letter through a real mailbox,
  with the body and postage checked in the database and an isolated recipient inbox
- mail errors retaining the server's reasons; test postage is fully consumed
- an in-range invitation and acceptance producing a party in the character database
- a remote invitation being declined without reaching the recipient's journal
- party stats and raid icons for an out-of-sight member being received and filtered
- a starting food item being consumed through its spell, with the saved stack
  count checked in the database and an unusable item returning the server reason

The `world` fixture in `tests/conftest.py` gives each scenario fresh accounts
and characters, and removes them afterwards.

## Player cooldowns and character details

`PlayerAPI.spellbook()` includes the observed spell's cost, readiness and
cooldown. Readiness checks resources and timers with the information available
to the client. The server decides cast validity for the chosen target and
position. `PlayerAPI.cooldown(spell)` and `PlayerAPI.item_cooldowns(guid)`
return remaining milliseconds and timer provenance. Explicit server timers
take precedence. A confirmed cast can also start an estimate from 1.12.1
client spell or item rules. Login restores server-supplied timers.

The character snapshot's `sheet` includes observed attributes, armor, attack
power, resistances, XP and rest state. Equipment and inventory metadata include
server-returned damage, stat bonuses and on-use effects where available.
Use `repair_item` or `repair_items` with a nearby repairer; the result reports
observed durability and the observed change in money.

### Inspect and trade

`PlayerAPI.inspect(guid)` requests inspection of a nearby player and exposes
the server-visible equipment slots. Trade starts with `request_trade(guid)`
and opens on the recipient with `open_trade()`. The `trade` snapshot shows
both sides' offers and acceptance state. `accept_trade()` validates against the
client's current revision internally; changing an offer clears prior acceptance.
Offers report that the command was sent. Only the server's `trade_completed`
event confirms settlement. Slot 6 is the game's non-transfer slot.
