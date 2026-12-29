# Local exploration

The fleet launcher uses local `explore_for` by default. The vision policy
is available in the separate comparison fixture. The planner picks the target and decides whether to search
again after each leg. The local implementation never requests an image or
calls a model. Planning, combat and other learning still run as configured.

The local planner, adviser and runtime report the same traversal skill names.
Use `approach_known_target` for a visible target, marker or remembered point,
`travel_to_known_place` for a learned destination, `follow_road_segment` for a
road leg and `move_by_bearing` for a single relative move. `search_nearby`
probes a local area. An adviser can request `explore_for` with scope
`one_viewpoint` or finish a plan with scope `objective`. The latter starts
only after the preceding steps have verified receipts. A failed travel step
ends the attempt before exploration starts.

## What the engine knows

* Each character keeps a private search state per map, optional quest and
  case-folded target name. The starting reference is the observed giver or
  the first search position. An explicit road direction in the quest text
  biases likely locations relative to the giver. A search can also run
  without a quest. No lookup of target spawns, zone scripts or destination
  coordinates enters the algorithm.
* The engine samples ground on a 25-yard lattice and separates vertical
  levels in 10-yard buckets. A spatial prior favors places close to the
  reference, then broadens over successive attempts. A previous sighting
  raises the weight around the last observed position.
* At the start and along the actual walk, a missing target lowers the
  probability of ground visible through terrain raycasts out to 72 yards.
  Each negative update multiplies the affected weights by 0.08, up to three
  times. This conservative range is a search heuristic. Actual discovery uses
  the full player perception system. A failed route does not establish that
  the destination was searched.
* A preliminary screen picks up to 16 separated viewpoints. Each needs a
  complete walkable route within 145 yards, checked for water. The engine
  ranks them by visible probability mass divided by 60 plus route yards plus
  180 times estimated additional-pull probability. The constants are
  heuristics. Exposure uses the route and visible enemies.
  The engine remembers 12 recent destinations and up to 4,096 negative
  cells per search for up to 32 searches, saved in `exploration.json`.
* The scheduler owns movement. The search checks for discoveries while
  walking and preserves the outer survival guard. Dashboard waypoints and
  search results use the existing search report with a local source.

## Live benchmark

The server fixture creates two disposable characters per case. It gives them
the same class, race, level, starting position, starter gear and active quest.
The position and giver reference come from recorded gameplay. Both characters
start with empty search histories. The fixture requires the target to be unseen
and retrieves the quest text through the client. Normal movement speed applies.
The test accounts and characters are deleted at teardown.

Both arms repeatedly run the search skill through the reaction scheduler.
Combat interrupts a search and the character uses basic melee against an
attacker. No general planner chooses the next skill. Vision uses the current
Qwen2.5-VL 3B waypoint selector at temperature zero with player maps and
validated options. The fixture waits directly for each vision request,
bypassing background admission. Inference calls count search requests,
including retries. The local score uses the untrained route risk estimate.

Stop at the first name match in the player-visible snapshot, death, or 180
seconds. Sample client positions every 100 ms and sum 3D segments, including
travel on unsuccessful runs. The client updates its position in movement
increments, so this approximates distance. Record a death or timeout separately
from time to discovery. The median of successes can favor the arm that only
finds easy targets. Compare both outcomes for each start.

The four primary quests have two starts each. Five additional quests each
have one start and use the same policy. They test transfer to other targets.
Concurrent disposable characters share a living server with normal players
and the live swarm. Mob movement, aggro and inference load can vary.
These runs measure discovery, without measuring quest completion or how often
an autonomous planner would call the skill.

### Reproduction

With the local server, client data, navigation service and vision backend
configured, run the following from the checkout. Use an empty report directory.

```bash
export WOWSWARM_REQUIRE_SERVER=1
export WOWSWARM_EXPLORATION_REPORT="$(mktemp -d)"
for index in 0 1; do
  python -m pytest --long-scenarios -n 8 tests/server/test_exploration.py \
    -k "(sarvis or mcbride or talin or fipps) and $index" || exit 1
done
python -m pytest --long-scenarios -n 10 tests/server/test_exploration.py \
  -k "griknir or llane or dughan or iverron or thorgas"
python scripts/compare-exploration.py "$WOWSWARM_EXPLORATION_REPORT"
```

### Results

Cells give the outcome and elapsed time, total distance, and search inference
calls. Start numbers select recorded positions within each quest.

| Target | Start | Vision | Local |
|---|---|---|---|
| Samuel Fipps | 0 | death 56.7s / 228 yd / 3 | 8.1s / 53 yd / 0 |
| Samuel Fipps | 1 | 30.7s / 203 yd / 3 | 45.1s / 308 yd / 0 |
| Marshal McBride | 0 | timeout 180.1s / 1252 yd / 14 | 22.5s / 148 yd / 0 |
| Marshal McBride | 1 | timeout 180.0s / 739 yd / 128 | 23.7s / 160 yd / 0 |
| Shadow Priest Sarvis | 0 | timeout 180.1s / 1210 yd / 14 | timeout 180.1s / 1203 yd / 0 |
| Shadow Priest Sarvis | 1 | timeout 180.0s / 1129 yd / 12 | timeout 180.1s / 1250 yd / 0 |
| Talin Keeneye | 0 | 16.2s / 106 yd / 2 | 68.4s / 465 yd / 0 |
| Talin Keeneye | 1 | 19.5s / 122 yd / 2 | 64.2s / 432 yd / 0 |

| Search | Found | Timeout | Death | Median if found | Total distance | Calls |
|---|---:|---:|---:|---:|---:|---:|
| vision | 3/8 | 4 | 1 | 19.5s | 4,988 yd | 178 |
| local | 6/8 | 2 | 0 | 34.4s | 4,019 yd | 0 |

The local policy discovered three additional targets in the eight primary
pairs. Vision was faster on every shared success. Talin illustrates a weakness
of the spatial prior. Both local trials first walked back toward Sten while
staying west of him. The policy can use the direction of the clue, but cannot
recognize the lake or infer how far along the road the camp is.

A single McBride run produced 128 vision requests. Of those, 119 repeated
one destination. Its projected x coordinate rounded across a 25-yard cell
boundary when converted to a giver-relative offset. The route validator
then rejected the reconstructed cell as already checked or blocked. The
benchmark immediately requested another search. Excluding that entire run
leaves 50 vision calls on seven starts. These counts should not be used to
forecast live planner load.

Both policies missed Sarvis twice. After the runs, an independent check cast
rays between his server spawn and sampled player positions. Local search came
within 19.5 and 48.2 yards. Terrain blocked the spawn from all 83 and 123
samples within the 130-yard client sight range, respectively. Distance alone
would have given a misleading result.

### Additional quests

| Target | Start | Vision | Local |
|---|---|---|---|
| Marshal Dughan | 0 | 22.7s / 110 yd / 2 | timeout 180.1s / 1244 yd / 0 |
| Grik'nir the Cold | 0 | timeout 180.0s / 1017 yd / 13 | timeout 180.0s / 1217 yd / 0 |
| Iverron | 0 | death 59.6s / 27 yd / 1 | timeout 180.0s / 1225 yd / 0 |
| Llane Beshere | 0 | timeout 180.1s / 1097 yd / 12 | death 174.9s / 946 yd / 0 |
| Thorgas Grimson | 0 | timeout 180.1s / 993 yd / 13 | timeout 180.1s / 1211 yd / 0 |

| Search | Found | Timeout | Death | Median if found | Total distance | Calls |
|---|---:|---:|---:|---:|---:|---:|
| vision | 1/5 | 3 | 1 | 22.7s | 3,244 yd | 41 |
| local | 0/5 | 4 | 1 | — | 5,844 yd | 0 |

Across all 13 pairs, local found 6 targets, walked 9,863 yards, and died once.
Vision found 4, walked 8,232 yards, died twice and made 219 inference calls.
Vision was faster on all three shared successes. The local policy did poorly
on the extra quests. In the Dughan case the player began 183 yards from the
target and never got closer. The search favored moving back toward the giver,
even though the character was already on the outskirts of the destination.
For Llane, the player passed within 16.3 yards of the spawn. None of 209
sampled positions in sight range had a clear ray. The next useful test is
whether searches distinguish building entrances and disconnected sight lines
and can keep looking near an inferred destination away from the giver.

### Follow-up on the two Sarvis misses

In the first run the last eight proposals failed before movement. The 16
preferred points had no eligible routes. A separate navmesh check found 17
reachable ground samples within budget before water and recency filtering.
The engine now checks the remaining local candidates in ranked batches if
the first set has no reachable route. Only this primary case hit that failure
in the 13 local traces. The paired scores above retain the original policy.

The follow-ups used new disposable characters at the two timeouts, keeping
the same giver, quest and level. The first search history was reconstructed
from sampled movement and completed waypoints. The reconstruction reproduced
the stall before the fix. The second used the search state saved after the
last completed leg and continued with the original policy. Neither is a
continuous play session. Health, surrounding mobs and an interrupted leg
may differ from uninterrupted play.

* Start 0 reached another 16 waypoints and walked 1,252 more yards with
  the fallback. The target never appeared in the additional 180 seconds.
* Start 1 reached four more waypoints, walked 436 yards and died after
  177.6 additional seconds. Its route took it into combat with Scarlet Converts.

These are diagnostic continuations outside the paired results. The temporary
test selection also matched three unrelated completed cases because the file
name contained "sarvis". The starting visibility check rejected them, and
they contributed no scores. The first continuation's runner was stopped
during teardown to avoid starting more unrelated cases. A separate database
check confirmed the disposable characters were removed.

## Remote search

Use `--hierarchical-search` on the encounter swarm to enable revision 49 of
`explore_for`. The original local policy is the default. Both run one movement leg per planner request.

The new policy first chooses a candidate area, then ranks reachable viewpoints.
The area proposals come from compass words in the quest text relative to an
observed giver, previously visited places, named areas the character enters
and observed road signs. A bearing produces several possible distances and
side branches. Each search remembers up to 64 candidates in the character's
`exploration.json`. Negative terrain-visible scans and failed movement lower
scores. Passing through the starting area again supplies no new destination.
The candidate weights and distances are heuristic. The agent updates them
with its observations. It does not train the rules for interpreting language.

Each leg can use nearby road samples projected to walkable ground, with
a penalty for estimated exposure along the actual proposed path. A matching
named minimap dot overrides broad search with a temporary estimate from
a compass bearing, horizontal distance (`approx_yards`) and signed elevation
relative to the observer (`approx_vertical_yards`, positive above). Both distances
are rounded to five yards. The horizontal distance controls marker range.
Elevation is a headless extension derived from the position in the client update.
We have verified the stock marker and name but have no evidence that the original
minimap displays numeric elevation. Both local search and `approach_known_target` project near
the estimated floor. Visual contact is required for discovery.
The client reads road boards at board height and applies the pointer axis of
five calibrated display models. An arrow indicates a direction from the
post. Only the post has a known position. A bend can take a road away from
the direct bearing to the destination.

### Remote comparison

Use a separate empty report directory for these tests. Run one policy at
a time to avoid having the two arms fight the same enemies together.

```bash
export WOWSWARM_REQUIRE_SERVER=1
export WOWSWARM_EXPLORATION_REPORT="$(mktemp -d)"
for policy in local hierarchical; do
  python -m pytest --long-scenarios -n 5 tests/server/test_exploration.py::test_remote \
    -k "$policy" || exit 1
done
python scripts/compare-exploration.py "$WOWSWARM_EXPLORATION_REPORT"
```

Pairs use level 6 warriors with starter gear, placed at each giver. The fixture
marks prerequisite quests rewarded where necessary and accepts the test
quest through the client. The skill gets the target name and quest reference.
No target coordinates are supplied. A shared driver runs the skill, defends
with basic melee, and stops timing after visual discovery, death or 300 seconds.
After discovery, the same scripted handoff approaches the observed NPC and
tries to turn in the quest. Rewards are checked in the character database.
The benchmark measures search from empty histories. It cannot measure
autonomous skill choice or whether experience improves later attempts.

### Remote results on the isolated server

One fresh pair per quest. Each cell gives the stopping outcome, elapsed
seconds and approximate yards walked. All discoveries led to confirmed
rewards. Neither policy made any model calls.

| Quest | Local | Hierarchical |
|---|---|---|
| Coldridge Valley Mail Delivery | Found 60.6 s / 403 yd | Found 48.8 s / 314 yd |
| Report to Goldshire | Timeout 300 s / 1,663 yd | Found 99.2 s / 656 yd |
| Report to Sen'jin Village | Timeout 300 s / 2,034 yd | Found 121.2 s / 818 yd |
| Dolanaar Delivery | Death 71.3 s / 265 yd | Death 88.2 s / 311 yd |
| A Good Friend | Timeout 300 s / 1,921 yd | Death 264.6 s / 1,010 yd |

Local had one reward, one death and three timeouts. Hierarchical had three
rewards and two deaths. The latter traveled 3,110 yards across all trials
versus 6,286 for local. Death ends a run early, so less distance alone does
not establish efficiency. The Durotar trace went from an eastward clue to
the observed south arrow for Sen'jin Village and then a named minimap dot.

These are development cases. In an earlier pilot both policies found only
Talin, with two local deaths and four hierarchical deaths. Between runs we
excluded origin area mentions, adjusted road preference and increased the
penalty for predicted pulls. The second run used the updated sign perception
for both arms. These changes were developer interventions. The same cases
were reused and mob positions and combat outcomes can vary.

A separate replay restored only the saved region scores at the initial
position with the same quest details. The first-ranked region changed in
all five cases. For example, the failed Dolanaar run favored 460 yards
south over 220 yards south. This tests retained spatial evidence only.
Search interruptions do not currently train the retreat model on the
approach that drew aggro. A combat interruption is also not evidence that
an unseen destination was empty.
